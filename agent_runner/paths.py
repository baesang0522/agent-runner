"""파일 분리와 무관하게 유지하는 저장소 루트와 기본 설정 경로."""
from pathlib import Path


HERE = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = HERE / 'projects.json'
