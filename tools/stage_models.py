"""预下载并冻结三个模型的 revision。将数据目录下的 weights/ 整体同步到离线主机。

下载源（--source，或环境变量 XWSEM_WEIGHTS_SOURCE）：
  auto        默认。探测 huggingface.co，可达用 hf，不可达用 modelscope。
  hf          Hugging Face 官方（需出海直连）。
  hf-mirror   国内镜像 https://hf-mirror.com。注意：xet 存储的仓库
              （如 Qwen3-VL-8B-Instruct）大文件 404，不能完整下载。
  modelscope  ModelScope git-lfs。国内 CDN 实测 30~60 MB/s，三个仓库均可用。

modelscope 下载后按 HF 官方文件集合裁剪（保证跨源权重摘要一致），
revision 锁里分别记录各源 commit。
"""
import argparse
import json
import os
import subprocess
import sys
from urllib.error import URLError
from urllib.request import urlopen

from xwsem.layout import data_root

REPOS = ("Qwen/Qwen3-VL-8B-Instruct", "Qwen/Qwen3-VL-Embedding-2B", "Qwen/Qwen3-ASR-1.7B")
KEEP_SUFFIX = {".json", ".jinja", ".safetensors", ".txt", ".model"}
MS_BASE = "https://modelscope.cn"


def hf_api(endpoint, repo):
    """返回 (commit_sha, 文件名列表)。镜像 API 在国内可用。"""
    with urlopen(f"{endpoint}/api/models/{repo}", timeout=15) as resp:
        data = json.load(resp)
    return data["sha"], [s["rfilename"] for s in data.get("siblings", [])]


def pin(lock_path, lock, repo, source, sha):
    entry = lock.get(repo)
    if isinstance(entry, str):
        entry = {"hf": entry}
    lock[repo] = dict(entry or {}, **{source: sha})
    lock_path.write_text(json.dumps(lock, indent=2))


def weights_dir():
    root = data_root() / "weights"
    root.mkdir(parents=True, exist_ok=True)
    return root


def download_hf(endpoint):
    os.environ.setdefault("HF_ENDPOINT", endpoint)
    from huggingface_hub import HfApi, snapshot_download
    root = weights_dir()
    lock_path = root / "revisions.json"
    lock = json.loads(lock_path.read_text()) if lock_path.exists() else {}
    for repo in REPOS:
        entry = lock.get(repo, {})
        revision = entry if isinstance(entry, str) else entry.get("hf")
        if not revision:
            revision = HfApi().model_info(repo).sha
            pin(lock_path, lock, repo, "hf", revision)
        snapshot_download(repo_id=repo, revision=revision,
                          local_dir=root / repo.split("/")[1],
                          allow_patterns=["*.json", "*.jinja", "*.safetensors", "*.txt", "*.model"])
    lock_path.write_text(json.dumps(lock, indent=2))


def download_modelscope():
    root = weights_dir()
    lock_path = root / "revisions.json"
    lock = json.loads(lock_path.read_text()) if lock_path.exists() else {}
    meta = {}
    try:
        for repo in REPOS:
            sha, files = hf_api("https://hf-mirror.com", repo)
            entry = lock.get(repo, {})
            if not isinstance(entry, str) and not entry.get("hf"):
                pin(lock_path, lock, repo, "hf", sha)
            meta[repo] = files
    except URLError as exc:
        print(f"警告：HF 镜像 API 不可达（{exc}），无法按 HF 文件集裁剪，保留仓库全部文件", file=sys.stderr)
    for repo in REPOS:
        name = repo.split("/")[1]
        dest = root / name
        if dest.exists() and not (dest / ".git").exists():
            raise SystemExit(f"{dest} 已存在且不是 ModelScope 仓库，请沿用原下载源或使用其他数据目录")
        if not dest.exists():
            subprocess.run(["git", "clone", "--depth", "1", f"{MS_BASE}/{repo}.git", dest], check=True)
        head = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        pinned = (lock.get(repo) or {}).get("modelscope") if isinstance(lock.get(repo), dict) else None
        if pinned and pinned != head:
            subprocess.run(["git", "-C", dest, "fetch", "--depth", "1", "origin", pinned], check=True)
            subprocess.run(["git", "-C", dest, "checkout", "-q", pinned], check=True)
        else:
            pin(lock_path, lock, repo, "modelscope", head)
        subprocess.run(["git", "-C", dest, "lfs", "pull"], check=True)
        if repo in meta:
            for path in sorted(dest.iterdir()):
                if path.is_file() and path.suffix in KEEP_SUFFIX and path.name not in meta[repo]:
                    path.unlink()
                    print(f"已删除 {name}/{path.name}（HF 官方仓库无此文件）")
    lock_path.write_text(json.dumps(lock, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=os.environ.get("XWSEM_WEIGHTS_SOURCE", "auto"),
                        choices=["auto", "hf", "hf-mirror", "modelscope"])
    args = parser.parse_args()
    source = args.source
    if source == "auto":
        try:
            urlopen("https://huggingface.co/api/models/Qwen/Qwen3-VL-8B-Instruct", timeout=4)
            source = "hf"
        except (URLError, OSError):
            source = "modelscope"
            print("huggingface.co 不可达，改用 modelscope 源", file=sys.stderr)
    if source == "hf":
        download_hf("https://huggingface.co")
    elif source == "hf-mirror":
        download_hf("https://hf-mirror.com")
    else:
        download_modelscope()


if __name__ == "__main__":
    main()
