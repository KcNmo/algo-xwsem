"""预下载并冻结三个模型的 revision。将 weights/ 整体同步到离线主机。"""
import json
from xwsem.layout import data_root

from huggingface_hub import HfApi, snapshot_download

root = data_root() / "weights"
root.mkdir(parents=True, exist_ok=True)
lock = root / "revisions.json"
if not lock.exists():
    repos = ("Qwen/Qwen3-VL-8B-Instruct", "Qwen/Qwen3-VL-Embedding-2B", "Qwen/Qwen3-ASR-1.7B")
    revisions = {r: HfApi().model_info(r).sha for r in repos}
    lock.write_text(json.dumps(revisions, indent=2))
for repo, revision in json.loads(lock.read_text()).items():
    snapshot_download(repo_id=repo, revision=revision, local_dir=root / repo.split("/")[1],
                      allow_patterns=["*.json", "*.jinja", "*.safetensors", "*.txt", "*.model"])
