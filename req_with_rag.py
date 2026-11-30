"""Проверочный скрипт для класса RagAssistant: запрос к LLM с использованием RAG.

Демонстрирует полный цикл:
  1. подготовка данных   (чанкинг -> эмбеддинги -> индекс FAISS)
  2. сохранение/загрузка эмбеддингов и индекса (переключатели)
  3. RAG-запрос: векторный поиск -> промпт (внешний шаблон) -> ответ Ollama
  4. debug_ask для отладки

Запуск:
    python req_with_rag.py [вопрос]

Если вопрос не передан - используется вопрос по умолчанию.
"""

import sys
from pathlib import Path

# Пакет проекта: RagAssistant и внешний шаблон промпта по умолчанию
from ai_engineer_preproject import RagAssistant, DEFAULT_PROMPT_TEMPLATE

# Корень проекта (этот файл лежит в корне, рядом с pyproject.toml)
PROJECT_ROOT = Path(__file__).resolve().parent

# data_root - внешняя папка данных. Здесь для проверки берём корень проекта,
# чтобы docs/ (локальные .md) были доступны как docs_dir относительно data_root.
DATA_ROOT = "/home/wirekit69/ai_engineer_preproject_DATA/"
DOCS_DIR = "ollama_docs"                    # относительно data_root
INDEX_NAME = "local_indexes/MY_index.faiss"   # относительно data_root
EMBEDDINGS_NAME = "local_embeddings/chunk_embeddings.npy"  # относительно data_root
LOCAL_MODEL_DIR = "local_embed_model"         # относительно data_root

# Переключатели (см. параметры конструктора RagAssistant):
# - embed_source: "hf" (скачать с HuggingFace) | "local" (грузить локальную копию)
# - embed_save_to_local: при "hf" сохранить скачанную модель локально
# - index_source: "build" (построить из чанков) | "local" (загрузить из файла)
# - index_save_to_local: при "build" сохранить построенный индекс
USE_LOCAL_EMBED = False      # True -> грузить локальную копию модели эмбеддера
SAVE_EMBED_LOCAL = False     # True -> при скачивании с HF сохранить модель локально
USE_LOCAL_INDEX = False      # True -> загрузить индекс из INDEX_NAME
SAVE_INDEX_LOCAL = False     # True -> при построении сохранить индекс в INDEX_NAME


def build_rag(prn_debug: bool = False) -> RagAssistant:
    """Создаёт и подготавливает RagAssistant по текущим переключателям."""
    rag = RagAssistant(
        data_root=DATA_ROOT,
        docs_dir=DOCS_DIR,
        embed_model_name="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        index_name=INDEX_NAME,
        top_k=3,
        ollama_url="http://localhost:11434",
        api_key=None,                 # локальный Ollama, ключ не нужен
        llm_model="qwen2.5:1.5b",
        chunk_max_chars=800,
        chunk_min_chars=50,
        extensions={".md", ".mdx"},
        prompt_template=DEFAULT_PROMPT_TEMPLATE,   # внешний шаблон (можно подменить)
        embed_source="local" if USE_LOCAL_EMBED else "hf",
        embed_local_path=LOCAL_MODEL_DIR,
        embed_save_to_local=SAVE_EMBED_LOCAL,
        index_source="local" if USE_LOCAL_INDEX else "build",
        index_save_to_local=SAVE_INDEX_LOCAL,
        prn_debug=prn_debug,
    )

    if prn_debug:
        print("=== Свойства экземпляра (кроме данных) ===")
        for k, v in rag.show_properties().items():
            print(f"  {k}: {v}")
        print()

    # Полный прогон подготовки по переключателям:
    #   чанкинг -> эмбеддинги -> индекс (build|local, с опц. сохранением)
    rag.prepare()
    if prn_debug:
        print(f"Чанков: {len(rag.chunks)} | индекс готов: {rag.index is not None}")
        print()

    # Демонстрация ручного сохранения/загрузки эмбеддингов (вне prepare)
    if not USE_LOCAL_INDEX:
        saved = rag.save_embeddings(EMBEDDINGS_NAME)
        if prn_debug:
            print(f"Эмбеддинги сохранены: {saved}")
    else:
        loaded = rag.load_embeddings(EMBEDDINGS_NAME)
        if prn_debug:
            print(f"Эмбеддинги загружены: {loaded.shape}")
    if prn_debug:
        print()

    return rag


def main() -> None:
    # Разбор флагов командной строки: --print-debug включает подробную печать
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    prn_debug = "--print-debug" in sys.argv[1:]
    question = args[0] if args else "Как сменить папку, в которой Ollama хранит модели?"

    rag = build_rag(prn_debug=prn_debug)

    if prn_debug:
        print("=== debug_ask (чанки + ответ) ===")
        rag.debug_ask(question)
    else:
        print("=== search (только ответ) ===")
        answer = rag.search(question)
        print(answer)


if __name__ == "__main__":
    main()
