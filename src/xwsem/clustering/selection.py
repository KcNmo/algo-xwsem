"""按业务行筛选后再合并同文件，保留匹配范围内的所有别名。"""
from collections import defaultdict
from datetime import datetime
import json
import unicodedata

import numpy as np

from ..evaluation.similarity import matrices, normalize, scope
from ..features.identity import business_key
from ..finished_range import FinishedRange
from ..layout import BEIJING
from ..records import DIMS


def canonical(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def filters(scope_id, start_date, end_date, album_id, asset_id, asset_list, education_stage,
            subject, knowledge_point):
    assets = set(asset_id)
    if asset_list:
        lines = asset_list.read_text(encoding="utf-8-sig").splitlines()
        names = {s.strip() for s in lines if s.strip()}
        if not names:
            raise ValueError("素材 ID 文件为空")
        assets.update(names)
    return dict(scope_id=scope_id, start_date=start_date, end_date=end_date,
                albums=sorted(set(album_id)), assets=sorted(assets),
                education_stage=list(education_stage), subjects=list(subject), knowledge_points=list(knowledge_point))


def describe(fields):
    general = fields.get("general") or {}
    education = fields.get("education") or {}
    return dict(summary=general.get("summary"), keywords=general.get("keywords") or [],
                idea=fields["creative"].get("creative_idea"), setting=fields["presentation"].get("setting"),
                **{k: education.get(k) or [] for k in ("education_stage", "subjects", "knowledge_points")})


def select(source, criteria, scratch, *, records=None, max_records=0):
    dates = FinishedRange.from_config(dict(finished_time_range={k: criteria[k] for k in ("start_date", "end_date")}))
    assets, albums = set(criteria["assets"]), set(criteria["albums"])
    edu = {k: set(map(canonical, criteria[k])) for k in ("education_stage", "subjects", "knowledge_points")}
    chosen, aliases = {}, defaultdict(list)
    domain = criteria["scope_id"]
    for folder, rows in source.parts():
        facts = None
        for r in rows:
            if (r.get("available_to") is not None or r.get("deleted") or r.get("revoked")
                    or (criteria["scope_id"] is not None and scope(r) != criteria["scope_id"])
                    or (assets and str(r["asset_id"]) not in assets)
                    or (albums and str(r["album_id"]) not in albums) or not dates.includes(r)):
                continue
            if facts is None:
                with (folder / "facts.jsonl").open(encoding="utf-8") as f:
                    facts = [json.loads(line) for line in f]
            item = facts[r["pos"]]
            cid = r["content_id"]
            if item["feature_id"] != r["feature_id"] or item["content_id"] != cid:
                raise ValueError("索引与特征行不匹配")
            entry = describe(item["fields"])
            if any(values and values.isdisjoint(map(canonical, entry[k])) for k, values in edu.items()):
                continue
            if domain is None:
                domain = scope(r)
            if domain != scope(r):
                raise ValueError("范围包含多个授权域，请用 --scope-id 指定一个域")
            _, _, album, aid, version = business_key(r)
            time = r.get("create_time")
            day = datetime.fromtimestamp(time, BEIJING).date().isoformat() if type(time) is int else None
            alias = dict(album=album, id=aid, version=version, date=day)
            if records is not None:
                if len(records) >= max_records:
                    raise ValueError("超出精确复核记录上限，请缩小范围或单独运行主题聚类")
                if not day:
                    raise ValueError("逐日回看要求所有记录具有创建时间")
                # 每条业务记录使用自己的特征。不能借用同文件较新别名的转写。
                records.append((time, business_key(r), folder, r, item, alias))
            aliases[cid].append(alias)
            # 同文件可能对应不同口播和模型输出，选择覆盖最全的一整行，不混拼。
            rank = (len(r["missing"]), business_key(r), r["feature_id"])
            if cid not in chosen or rank < chosen[cid][0]:
                chosen[cid] = rank, folder, r["pos"], dict(entry, content_id=cid, primary=alias,
                                                          missing=r["missing"], feature_id=r["feature_id"])
    if not chosen:
        raise ValueError("选定范围没有可用成片")
    files, locations = [], defaultdict(list)
    for cid in sorted(chosen):
        _, folder, pos, entry = chosen[cid]
        locations[folder].append((len(files), pos))
        files.append(dict(entry, aliases=aliases[cid]))
    return files, load_vectors(locations, len(files), scratch), domain


def load_vectors(locations, size, scratch):
    # 大样本用工作目录下的临时 mmap，避免同时常驻十路矩阵。
    vectors = {}
    for key, dim in DIMS.items():
        shape = (size, dim)
        vectors[key] = (np.empty(shape, np.float32) if size <= 5000 else
                        np.memmap(scratch / key, mode="w+", dtype=np.float32, shape=shape))
    for folder, pairs in locations.items():
        ids, positions = np.array(pairs).T
        for key, x in matrices(folder).items():
            vectors[key][ids] = normalize(x[positions])
    return vectors
