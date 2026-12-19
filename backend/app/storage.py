import json
import os
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'data'
LOCK = threading.RLock()
DEFAULT = {'download_dir': 'downloads', 'cookie': '', 'weibo_cookie': '', 'instagram_cookie': '',
           'youtube_cookie': '', 'cache_seconds': 120,
           'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'}


def inside_root(value: str) -> Path:
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT) or path == ROOT:
        raise ValueError('保存目录必须是 tik_vid 内的子目录')
    # Keep application sources separate from generated downloads.
    if path.parts[len(ROOT.parts)].lower() in {'backend', 'frontend', '.venv', 'data', '.git'}:
        raise ValueError('请选择 downloads 或其他独立的项目内目录')
    return path


def read_json(name, default):
    with LOCK:
        path = DATA / name
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            raise ValueError(f'{name} 无法读取，请检查文件（未覆盖原文件）')


def write_json(name, value):
    with LOCK:
        DATA.mkdir(exist_ok=True)
        target = DATA / name
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temporary, target)


def config():
    cfg = DEFAULT | read_json('config.json', {})
    cfg['resolved_download_dir'] = str(inside_root(cfg['download_dir']))
    return cfg


def save_config(values):
    with LOCK:
        cfg = config() | values
        inside_root(cfg['download_dir'])
        cfg.pop('resolved_download_dir', None)
        write_json('config.json', cfg)


def history():
    return read_json('history.json', [])


def record(item):
    with LOCK:
        write_json('history.json', [item, *history()][:200])
