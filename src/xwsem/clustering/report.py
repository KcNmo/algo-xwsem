"""本地交付。聚类与分数保留全量，过大时仅对交互地图和清单抽样。"""
import csv
from importlib.metadata import version
from pathlib import Path
import tempfile

import numpy as np

from ..evaluation.business.report import cell, inline
from ..evaluation.scoring import load_rules
from ..evaluation.similarity import Snapshot
from ..features.version import feature_version
from ..records import digest, encode, sha
from ..snapshot import save
from . import VIEWS, RESOLUTIONS
from .config import configure
from .graph import communities, graph, neighbors, project
from .review import review as review_report
from .selection import filters, select
from .statistics import breakdown, recall, stability, summarize, number, SAMPLE


def xy(point):
    return [round(float(v), 5) for v in point] if np.isfinite(point).all() else None


def render(root, payload):
    def read(name):
        return Path(__file__).with_name(name).read_text(encoding="utf-8")
    html = read("template.html").replace("/*STYLE*/", read("report.css")).replace("/*SCRIPT*/", read("report.js"))
    html = html.replace("/*REVIEW*/", read("review.js"))
    (root / "cluster_report.html").write_text(html.replace("/*DATA*/", inline(payload)), encoding="utf-8")


def analyze(root, files, vectors, meta, params, rules, review):
    n = len(files)
    seed, limit = params["seed"], params["html_limit"]
    sample = (sorted(np.random.default_rng(seed).choice(n, limit, replace=False).tolist())
              if 0 < limit < n else list(range(n)))
    labels_by_view = {k: v["label"] for k, v in params["profiles"].items()}
    payload = dict(files=[dict(files[i], i=i) for i in sample], meta=meta, views={},
                   names={**VIEWS, **labels_by_view}, review=review)
    rules = dict(rules, cluster_views=params["profiles"])
    meta["html_files"] = len(sample)
    with ((root / "cluster_members.csv").open("w", encoding="utf-8-sig", newline="") as member_file,
          (root / "cluster_summary.csv").open("w", encoding="utf-8-sig", newline="") as summary_file,
          (root / "coordinates.jsonl").open("w", encoding="utf-8") as coordinates,
          (root / "clusters.jsonl").open("w", encoding="utf-8") as details):
        members, summary = csv.writer(member_file), csv.writer(summary_file)
        members.writerow(["view", "resolution", "file_index", "content_id", "album_id", "asset_id", "version",
                          "create_date", "cluster_id", "cluster_name", "center_score", "summary", "subjects"])
        summary.writerow(["view", "resolution", "cluster_id", "name", "mode", "files", "assets", "share",
                          "albums", "mean_score", "sampled", "pairs", "center_asset_id", "keywords", "subjects",
                          "p10", "high_score", "high_pairs", "high_rate"])
        for view in params["views"]:
            spec = params["profiles"][view]
            valid, ids, scores, methods = neighbors(vectors, view, rules, spec["neighbors"], params["exact_limit"])
            g = graph(ids, scores, spec["min_score"])
            trial = min(100., spec["min_score"] + params["quality"]["score_delta"])
            stricter = (graph(ids, scores, trial)
                        if params["quality"]["stability"] and trial > spec["min_score"] else None)
            coords, layout = project(valid, ids, scores, seed)
            meta["results"][view] = dict(methods=methods, edges=g.ecount(), projection=layout, levels={})
            if "hnsw" in methods:
                meta["results"][view]["ann"] = recall(vectors, valid, view, rules, ids, params["exact_limit"],
                                                      params["quality"]["ann_sample"], seed)
            result = dict(xy=[xy(coords[i]) for i in sample], near=[], levels={})
            payload["views"][view] = result
            for i, f in enumerate(files):
                near = [[j, number(s)] for j, s in zip(ids[i, :5].tolist(), scores[i, :5]) if j >= 0]
                coordinates.write(encode(dict(view=view, file_index=i, content_id=f["content_id"],
                                              xy=xy(coords[i]), near=near, feature_id=f["feature_id"],
                                              missing=f["missing"], primary=f["primary"])) + "\n")
            for i in sample:
                result["near"].append([[j, number(s), files[j]["primary"]["id"]]
                                       for j, s in zip(ids[i, :5].tolist(), scores[i, :5]) if j >= 0])
            for level in params["levels"]:
                labels = communities(g, valid, level, spec["min_size"], seed, spec["resolutions"])
                rows, stats, matrix, affinities = summarize(files, vectors, rules, view, labels, seed)
                if params["quality"]["stability"]:
                    other = communities(g, valid, level, spec["min_size"], seed ^ 1, spec["resolutions"])
                    stats["stability_ari"] = stability(labels, other)
                    if stricter is not None:
                        other = communities(stricter, valid, level, spec["min_size"], seed, spec["resolutions"])
                        stats.update(trial_min_score=trial, threshold_ari=stability(labels, other))
                result["levels"][level] = dict(groups=rows, labels=labels[sample].tolist(), matrix=matrix,
                                                **breakdown(files, labels, len(matrix)),
                                                scores=[number(affinities[i]) for i in sample])
                meta["results"][view]["levels"][level] = stats
                for row in rows:
                    center_id = files[row["center"]]["primary"]["id"]
                    details.write(encode(dict(row, view=view, resolution=level, center_asset_id=center_id)) + "\n")
                    summary.writerow([view, level, row["id"], cell(row["name"]), row["mode"], row["files"],
                                      row["assets"], row["share"], row["albums"], row["mean"], row["sampled"],
                                      row["pairs"], cell(center_id), cell(row["keywords"]), cell(row["subjects"]),
                                      row["p10"], row["high_score"], row["high_pairs"], row["high_rate"]])
                for i, f in enumerate(files):
                    label = int(labels[i])
                    name = rows[label - 1]["name"] if label > 0 else ("离群" if not label else "缺少特征")
                    for a in f["aliases"]:
                        members.writerow([view, level, i, cell(f["content_id"]), cell(a["album"]), cell(a["id"]),
                                          cell(a["version"]), a["date"], label, cell(name), number(affinities[i]),
                                          cell(f["summary"]), cell(f["subjects"])])
    render(root, payload)


def cluster(input, output, *, views="all", resolution="medium", scope_id=None, start_date=None, end_date=None,
            album_id=(), asset_id=(), asset_list=None, education_stage=(), subject=(), knowledge_point=(),
            neighbors=None, min_score=None, min_size=None, exact_limit=5000, html_limit=20000, seed=42, rules=None,
            cluster_config=None, review=False, publish=False):
    output = Path(output)
    if output.exists():
        raise FileExistsError("请为每次聚类选择新目录")
    rules = load_rules(rules) if rules else load_rules()
    profiles, quality, review_config = configure(cluster_config, rules, views, neighbors=neighbors,
                                                 min_score=min_score, min_size=min_size)
    names = list(profiles)
    if resolution not in (*RESOLUTIONS, "all"):
        raise ValueError("无效的聚类视角或粒度")
    if min(exact_limit, html_limit) < 0 or not 0 <= seed < 2**31:
        raise ValueError("近邻数和最小簇规模至少 2，分数须为 0–100，规模限制非负，种子为非负 31 位整数")
    try:
        versions = {name: version(name) for name in ("leidenalg", "igraph", "umap-learn", "faiss-cpu", "numpy")}
    except ModuleNotFoundError as exc:
        raise RuntimeError("请先安装聚类依赖：uv pip install -e '.[cluster]'") from exc
    criteria = filters(scope_id, start_date, end_date, album_id, asset_id, asset_list, education_stage,
                       subject, knowledge_point)
    levels = list(RESOLUTIONS) if resolution == "all" else [resolution]
    params = dict(views=names, levels=levels, profiles=profiles, quality=quality,
                  review=review_config if review else None, exact_limit=exact_limit, html_limit=html_limit,
                  seed=seed, sample_size=SAMPLE,
                  **{k: profiles[names[0]][k] for k in ("neighbors", "min_score", "min_size", "resolutions")})
    source = Snapshot.load(input)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        root = Path(tmp) / "report"
        root.mkdir()
        records = [] if review else None
        files, vectors, domain = select(source, criteria, Path(tmp), records=records,
                                        max_records=review_config["max_records"])
        # 只交付实际命中的素材记录，不把传入但未命中的 ID 写入报告。
        criteria["asset_count"] = len(criteria.pop("assets"))
        days = [a["date"] for f in files for a in f["aliases"] if a["date"]]
        meta = dict(schema_version=1, simulation=bool(source.manifest.get("simulation")), snapshot_id=source.checksum,
                    feature_version=feature_version(source.manifest), rules=rules, params=params, filters=criteria,
                    scope_id=domain, files=len(files), assets=sum(len(f["aliases"]) for f in files),
                    start=min(days, default=None), end=max(days, default=None), versions=versions, results={})
        meta["algorithm_version"] = "cluster-v2"
        meta["selection_digest"] = digest([(f["content_id"], f["aliases"]) for f in files])
        evidence = review_report(root, records, rules, review_config) if review else None
        if evidence:
            meta["review"] = evidence["summary"]
        analyze(root, files, vectors, meta, params, rules, evidence)
        source.check_unchanged()
        meta["checksums"] = {p.name: sha(p) for p in root.iterdir()}
        save(root / "manifest.json", meta)
        root.rename(output)
    result = dict(files=len(files), assets=meta["assets"], output=str(output), views=names, levels=levels)
    if review:
        result["review"] = meta["review"]
    if publish:
        from .publish import publish as upload
        result["publication"] = upload(output)
    return result
