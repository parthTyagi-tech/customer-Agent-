from functools import lru_cache
from pathlib import Path

DEFAULT_PROMPTS_DIR = Path(__file__).parent / "prompts"


@lru_cache(maxsize=16)
def load_prompt(name: str, prompts_dir: Path = DEFAULT_PROMPTS_DIR) -> str:
    """Load a prompt template from app/llm/prompts/<name>.txt."""
    path = prompts_dir / f"{name}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Prompt file is empty: {path}")
    return text
