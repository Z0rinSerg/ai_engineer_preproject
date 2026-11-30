from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, Self

import faiss
import httpx
import numpy as np
from sentence_transformers import SentenceTransformer

# ------------------------------------------------------------------ #
#  Внешний шаблон промпта (значение по умолчанию).                   #
#  Передаётся в конструктор как параметр prompt_template,            #
#  в классе не хардкодится.                                          #
# ------------------------------------------------------------------ #
DEFAULT_PROMPT_TEMPLATE = """Ты ассистент по документации Ollama.
Отвечай на вопрос пользователя, опираясь только на приведённые ниже фрагменты документации.
Если ответа во фрагментах нет - честно скажи, что не знаешь.
Ответ давай на русском языке.
В конце ответа на отдельной строке укажи источник в формате: Источник: <имя файла>.

Фрагменты документации:
{context}

Вопрос пользователя: {question}

Ответ:"""

# Допустимые значения переключателей
EmbedSource = Literal["hf", "local"]
IndexSource = Literal["build", "local"]


def _chunk_text(text: str, max_chars: int = 800, min_chars: int = 50) -> list[str]:
    """Новая реализация чанкинга (не переиспользует prj_functions).

    Режет Markdown по заголовкам ##; длинные секции дробит по параграфам
    (двойной перенос строки); фрагменты короче min_chars отбрасываются.
    """
    sections: list[str] = []
    current: list[str] = []
    for line in text.split("\n"):
        if line.startswith("## ") and current:
            sections.append("\n".join(current).strip())
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append("\n".join(current).strip())

    chunks: list[str] = []
    for section in sections:
        if not section:
            continue
        if len(section) <= max_chars:
            chunks.append(section)
            continue
        buf = ""
        for paragraph in section.split("\n\n"):
            if len(buf) + len(paragraph) + 2 <= max_chars:
                buf = f"{buf}\n\n{paragraph}" if buf else paragraph
            else:
                if buf:
                    chunks.append(buf.strip())
                buf = paragraph
        if buf:
            chunks.append(buf.strip())

    return [c for c in chunks if len(c) >= min_chars]


class RagAssistant:
    """RAG по локальной документации: чанкинг -> эмбеддинги -> FAISS -> Ollama.

    Все пути к данным (docs_dir, index_name, embed_local_path, пути
    эмбеддингов) задаются ОТНОСИТЕЛЬНО внешней папки data_root, которая
    может находиться где угодно, в т.ч. на удалённом сервере.
    """

    def __init__(
        self,
        data_root: str | Path,
        docs_dir: str | Path,
        embed_model_name: str,
        index_name: str,
        top_k: int = 3,
        ollama_url: str = "http://localhost:11434",
        api_key: str | None = None,
        llm_model: str = "qwen2.5:1.5b",
        chunk_max_chars: int = 800,
        chunk_min_chars: int = 50,
        extensions: set[str] | None = None,
        prompt_template: str | None = None,
        embed_source: EmbedSource = "hf",
        embed_local_path: str | Path = "local_embed_model",
        embed_save_to_local: bool = False,
        index_source: IndexSource = "build",
        index_save_to_local: bool = False,
        prn_debug: bool = False,
    ) -> None:
        if top_k <= 0:
            raise ValueError("top_k должен быть положительным целым")
        if embed_source not in ("hf", "local"):
            raise ValueError("embed_source должен быть 'hf' или 'local'")
        if index_source not in ("build", "local"):
            raise ValueError("index_source должен быть 'build' или 'local'")
        if not isinstance(prn_debug, bool):
            raise ValueError("prn_debug должен быть bool")

        self.data_root = Path(data_root)
        self.docs_dir = self._resolve(docs_dir)
        self.embed_model_name = embed_model_name
        self.index_name = index_name
        self.top_k = top_k
        self.ollama_url = ollama_url.rstrip("/")
        self.api_key = api_key
        self.llm_model = llm_model
        self.chunk_max_chars = chunk_max_chars
        self.chunk_min_chars = chunk_min_chars
        self.prompt_template = prompt_template if prompt_template is not None else DEFAULT_PROMPT_TEMPLATE
        self.prn_debug = prn_debug

        self.embed_source = embed_source
        self.embed_local_path = embed_local_path
        self.embed_save_to_local = embed_save_to_local
        self.index_source = index_source
        self.index_save_to_local = index_save_to_local

        default_exts = {".md", ".mdx"}
        if extensions is None or len(extensions) == 0:
            self.extensions = default_exts
        else:
            self.extensions = {e.lower().strip() for e in extensions if e.strip()}
            self.extensions = self.extensions or default_exts

        # Данные (не свойства): строятся лениво / явными методами
        self.chunks: list[dict[str, str]] = []
        self.chunk_embeddings: np.ndarray | None = None
        self.index: faiss.Index | None = None
        self._embed_model: SentenceTransformer | None = None

    # ------------------------------------------------------------------ #
    #  Пути (всё - относительно data_root)                               #
    # ------------------------------------------------------------------ #
    def _resolve(self, relative: str | Path) -> Path:
        """Разрешает относительный путь относительно data_root."""
        p = Path(relative)
        return p if p.is_absolute() else self.data_root / p

    def data_path(self, relative: str | Path) -> Path:
        """Абсолютный путь к ``relative`` внутри data_root.
        Для будущих папок (например, логов) без изменения интерфейса."""
        return self._resolve(relative)

    def _prn(self, *args: Any, sep: str = " ", end: str = "\n", file: Any = None) -> None:
        """Печатает только если включён флаг prn_debug (иначе молчит)."""
        if self.prn_debug:
            print(*args, sep=sep, end=end, file=file)

    # ------------------------------------------------------------------ #
    #  Модель эмбеддера: лениво, по переключателю embed_source           #
    # ------------------------------------------------------------------ #
    def _get_embed_model(self) -> SentenceTransformer:
        if self._embed_model is not None:
            return self._embed_model

        if self.embed_source == "local":
            path = self._resolve(self.embed_local_path)
            if not path.exists():
                raise FileNotFoundError(
                    f"Локальная копия модели эмбеддера не найдена: {path}. "
                    f"Укажите embed_source='hf' или сохраните модель локально."
                )
            self._embed_model = SentenceTransformer(str(path))
        else:
            self._embed_model = SentenceTransformer(self.embed_model_name)
            if self.embed_save_to_local:
                save_path = self._resolve(self.embed_local_path)
                save_path.mkdir(parents=True, exist_ok=True)
                self._embed_model.save(str(save_path))
        return self._embed_model

    # ------------------------------------------------------------------ #
    #  Документы и чанкинг                                               #
    # ------------------------------------------------------------------ #
    def load_documents(self) -> list[dict[str, str]]:
        """Читает .md/.mdx из docs_dir. Возвращает список {'path', 'text'}."""
        if not self.docs_dir.exists() or not self.docs_dir.is_dir():
            raise ValueError(f"Директория документов не существует: {self.docs_dir}")

        documents = []
        for path in sorted(self.docs_dir.rglob("*")):
            if path.suffix.lower() in self.extensions:
                documents.append({"path": str(path), "text": path.read_text(encoding="utf-8")})
        return documents

    def chunk_documents(self) -> list[dict[str, str]]:
        """Загружает документы и нарезает на чанки -> self.chunks."""
        documents = self.load_documents()
        if not documents:
            raise ValueError(f"Не найдено документов в {self.docs_dir} с расширениями {self.extensions}")

        temp: list[dict[str, str]] = []
        for doc in documents:
            for chunk in _chunk_text(doc["text"], self.chunk_max_chars, self.chunk_min_chars):
                temp.append({"text": chunk, "source": doc["path"]})
        if not temp:
            raise ValueError("После чанкинга не осталось ни одного валидного фрагмента.")
        self.chunks = temp
        return self.chunks

    # ------------------------------------------------------------------ #
    #  Эмбеддинги: вычисление / сохранение / загрузка (.npy)             #
    # ------------------------------------------------------------------ #
    def compute_embeddings(self) -> np.ndarray:
        """Считает эмбеддинги для self.chunks -> self.chunk_embeddings."""
        if not self.chunks:
            raise ValueError("Чанки пусты. Сначала вызовите chunk_documents().")
        texts = [c["text"] for c in self.chunks]
        emb = self._get_embed_model().encode(
            texts, normalize_embeddings=True, show_progress_bar=True
        ).astype(np.float32)
        self.chunk_embeddings = emb
        return emb

    def save_embeddings(self, relative_path: str | Path) -> Path:
        """Сохраняет эмбеддинги в data_root / relative_path (.npy). Создаёт папку."""
        if self.chunk_embeddings is None:
            raise ValueError("Эмбеддинги не посчитаны. Вызовите compute_embeddings().")
        path = self._resolve(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(path, self.chunk_embeddings)
        return path

    def load_embeddings(self, relative_path: str | Path) -> np.ndarray:
        """Загружает эмбеддинги из data_root / relative_path -> self.chunk_embeddings."""
        path = self._resolve(relative_path)
        if not path.exists():
            raise FileNotFoundError(f"Файл эмбеддингов не найден: {path}")
        self.chunk_embeddings = np.load(path)
        return self.chunk_embeddings

    # ------------------------------------------------------------------ #
    #  Индекс FAISS: построение / загрузка / сохранение                  #
    # ------------------------------------------------------------------ #
    def build_index(self) -> faiss.Index:
        """Строит IndexFlatIP по self.chunk_embeddings -> self.index.
        Если index_save_to_local=True - сразу сохраняет."""
        if self.chunk_embeddings is None:
            raise ValueError("Эмбеддинги не посчитаны. Вызовите compute_embeddings().")
        dim = self.chunk_embeddings.shape[1]
        self.index = faiss.IndexFlatIP(dim)
        self.index.add(self.chunk_embeddings)
        if self.index_save_to_local:
            self.save_index()
        return self.index

    def load_index(self) -> faiss.Index:
        """Загружает индекс из data_root / index_name -> self.index."""
        path = self._resolve(self.index_name)
        if not path.exists():
            raise FileNotFoundError(f"Файл индекса не найден: {path}")
        self.index = faiss.read_index(path.as_posix())
        return self.index

    def save_index(self) -> Path:
        """Сохраняет индекс в data_root / index_name. Создаёт папку."""
        if self.index is None:
            raise ValueError("Индекс не построен. Вызовите build_index().")
        path = self._resolve(self.index_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        faiss.write_index(self.index, path.as_posix())
        return path

    def ensure_index(self) -> faiss.Index:
        """Готовит индекс по переключателю index_source.
        'local' -> load_index(); 'build' -> build_index() (с опц. сохранением)."""
        if self.index is not None:
            return self.index
        if self.index_source == "local":
            return self.load_index()
        return self.build_index()

    def prepare(self) -> None:
        """Полный прогон подготовки по текущим переключателям:
        чанкинг -> эмбеддинги -> индекс (грузится/строится/сохраняется по флагам)."""
        self.chunk_documents()
        self.compute_embeddings()
        self.ensure_index()

    # ------------------------------------------------------------------ #
    #  Свойства (кроме данных)                                           #
    # ------------------------------------------------------------------ #
    _ALLOWED_PROPS = {
        "top_k", "ollama_url", "api_key", "llm_model", "chunk_max_chars",
        "chunk_min_chars", "extensions", "index_name", "docs_dir",
        "embed_model_name", "prompt_template", "embed_source",
        "embed_local_path", "embed_save_to_local", "index_source",
        "index_save_to_local", "prn_debug",
    }

    def set_properties(self, **kwargs: Any) -> Self:
        """Меняет значимые свойства (кроме данных). Возвращает self для цепочек.

        Допустимые ключи: top_k, ollama_url, api_key, llm_model, chunk_max_chars,
        chunk_min_chars, extensions, index_name, docs_dir, embed_model_name,
        prompt_template, embed_source, embed_local_path, embed_save_to_local,
        index_source, index_save_to_local.
        """
        for key, value in kwargs.items():
            if key not in self._ALLOWED_PROPS:
                raise ValueError(f"Неизвестное свойство: {key!r}")
            if key == "top_k" and value <= 0:
                raise ValueError("top_k должен быть положительным целым")
            if key == "embed_source" and value not in ("hf", "local"):
                raise ValueError("embed_source должен быть 'hf' или 'local'")
            if key == "index_source" and value not in ("build", "local"):
                raise ValueError("index_source должен быть 'build' или 'local'")
            if key == "prn_debug" and not isinstance(value, bool):
                raise ValueError("prn_debug должен быть bool")
            if key == "docs_dir":
                value = self._resolve(value)
            if key == "extensions" and (value is None or len(value) == 0):
                value = {".md", ".mdx"}
            if key == "prompt_template" and value is not None:
                value = str(value)
            setattr(self, key, value)
        return self

    def show_properties(self) -> dict[str, Any]:
        """Возвращает все значимые свойства (кроме самих данных: chunks/embeddings/index)."""
        return {
            "data_root": str(self.data_root),
            "docs_dir": str(self.docs_dir),
            "embed_model_name": self.embed_model_name,
            "index_name": self.index_name,
            "top_k": self.top_k,
            "ollama_url": self.ollama_url,
            "api_key_set": bool(self.api_key),
            "llm_model": self.llm_model,
            "chunk_max_chars": self.chunk_max_chars,
            "chunk_min_chars": self.chunk_min_chars,
            "extensions": sorted(self.extensions),
            "prompt_template_set": self.prompt_template is not DEFAULT_PROMPT_TEMPLATE,
            "embed_source": self.embed_source,
            "embed_local_path": str(self.embed_local_path),
            "embed_save_to_local": self.embed_save_to_local,
            "index_source": self.index_source,
            "index_save_to_local": self.index_save_to_local,
            "prn_debug": self.prn_debug,
            "chunks_count": len(self.chunks),       # только счётчик, не сами данные
            "embeddings_ready": self.chunk_embeddings is not None,
            "index_ready": self.index is not None,
        }

    # ------------------------------------------------------------------ #
    #  Векторный поиск                                                   #
    # ------------------------------------------------------------------ #
    def vector_search(self, question: str, top_k: int | None = None) -> list[dict[str, Any]]:
        """Возвращает top_k чанков, наиболее близких к запросу по смыслу."""
        if not question.strip():
            raise ValueError("question не должен быть пустым")
        if self.index is None or not self.chunks:
            raise ValueError("Индекс или чанки отсутствуют. Вызовите prepare() / build_index().")

        k = top_k if top_k is not None else self.top_k
        query_emb = self._get_embed_model().encode(
            [question], normalize_embeddings=True
        ).astype(np.float32)
        scores, indices = self.index.search(query_emb, k)

        results = [
            {
                "text": self.chunks[idx]["text"],
                "source": self.chunks[idx]["source"],
                "score": float(score),
            }
            for score, idx in zip(scores[0], indices[0])
            if idx != -1 and 0 <= idx < len(self.chunks)
        ]
        return results[:k]

    # ------------------------------------------------------------------ #
    #  Промпт (внешний шаблон) и генерация ответа                        #
    # ------------------------------------------------------------------ #
    def build_prompt(self, question: str, retrieved: list[dict[str, Any]]) -> str:
        """Собирает промпт из внешнего шаблона self.prompt_template, контекста и вопроса."""
        context_parts = [f"[файл: {r['source']}]\n{r['text']}" for r in retrieved]
        context = "\n\n---\n\n".join(context_parts)
        return self.prompt_template.format(context=context, question=question)

    def generate_answer(self, prompt: str) -> str:
        """Отправляет промпт в Ollama и возвращает сгенерированный ответ."""
        payload: dict[str, Any] = {"model": self.llm_model, "prompt": prompt, "stream": False}
        headers: dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        response = httpx.post(
            f"{self.ollama_url}/api/generate",
            json=payload,
            headers=headers,
            timeout=120,
        )
        response.raise_for_status()
        return response.json()["response"].strip()

    # ------------------------------------------------------------------ #
    #  Основной RAG-метод и отладка                                      #
    # ------------------------------------------------------------------ #
    def search(self, question: str, top_k: int | None = None) -> str:
        """Полный RAG-пайплайн: поиск -> промпт (внешний шаблон) -> ответ модели."""
        retrieved = self.vector_search(question, top_k=top_k)
        prompt = self.build_prompt(question, retrieved)
        return self.generate_answer(prompt)

    def debug_ask(self, question: str, top_k: int | None = None) -> str:
        """Показывает найденные чанки и финальный ответ - для отладки."""
        self._prn(f"Вопрос: {question}\n")
        retrieved = self.vector_search(question, top_k=top_k)
        self._prn("Найденные чанки:")
        for i, r in enumerate(retrieved, 1):
            self._prn(f"  #{i} [{r['source']}] score={r['score']:.3f}")
            self._prn(f"     {r['text'][:120].strip()}...")
        self._prn()
        answer = self.generate_answer(self.build_prompt(question, retrieved))
        self._prn(f"Ответ модели:\n{answer}\n")
        return answer
