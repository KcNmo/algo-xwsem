"""同一轮扫描分专辑累计命中位图。全库按 ID 和内容分别取并集。"""
import numpy as np

from .scoring import METRICS

SCOPES = {"global": "全库", "same_album": "专辑内", "cross_album": "跨专辑"}
LABELS = {"overall": "综合", "visual_context": "画面与内容", "visual": "画面", "script": "脚本",
          "creative": "创意", "marketing": "营销", "narrative": "叙事", "presentation": "表现",
          "same_file": "同一文件"}
BITS = {name: 1 << i for i, name in enumerate(("eligible", "same_file", *METRICS))}


def ratio(n, total):
    return n / total if total else None


def batch_stats(levels):
    total = sum(levels.values())
    known = total - levels.get("unknown", 0)
    repeated = levels.get("exact", 0) + levels.get("high", 0)
    return dict(total=total, evaluated=known, repeated=repeated, repeated_rate=ratio(repeated, total),
                coverage_rate=ratio(known, total), evaluated_repeated_rate=ratio(repeated, known))


class Counts:
    def __init__(self, size, thresholds):
        self.thresholds = thresholds
        self.flags = np.zeros((2, 4, size), dtype=np.uint16)
        self.unknown = [0, 0]
        self.best = np.full((2, len(LABELS)), np.nan)
        self.end = 0

    def add(self, ids, files, mask, same_album, missing_time, exact, scores):
        self.unknown[0] += missing_time[0]
        self.unknown[1] += missing_time[1]
        if not mask.any():
            return
        self.end = max(self.end, int(max(ids.max(), files.max())) + 1)
        valid = np.full(len(ids), BITS["eligible"] | BITS["same_file"], dtype=np.uint16)
        hit = exact.astype(np.uint16) * BITS["same_file"]
        for name, values in scores.items():
            valid[np.isfinite(values)] |= BITS[name]
            hit[values >= self.thresholds[name]] |= BITS[name]
        for i, selected in enumerate((mask & same_album, mask & ~same_album)):
            if not selected.any():
                continue
            for dest, keys, flags in zip(self.flags[i], (ids, files, ids, files),
                                         (valid, valid, hit, hit), strict=True):
                np.bitwise_or.at(dest, keys[selected], flags[selected])
            for j, name in enumerate(LABELS):
                values = scores[name] if name in scores else np.where(exact, 100., np.nan)
                self.best[i, j] = np.fmax(self.best[i, j], np.fmax.reduce(values[selected]))

    def finish(self):
        same, cross = self.flags[:, :, :self.end]
        def summarize(flags, best, unknown):
            def counts(key):
                return [int(np.count_nonzero(f & BITS[key])) for f in flags]
            eligible, files, _, _ = counts("eligible")
            metrics = {}
            for name, top in zip(LABELS, best, strict=True):
                n, m, hits, unique = counts(name)
                metrics[name] = dict(evaluated_ids=n, evaluated_files=m, missing_ids=eligible - n,
                    high_ids=hits, high_files=unique, high_id_rate=ratio(hits, n),
                    high_file_rate=ratio(unique, m), coverage_rate=ratio(n, eligible),
                    threshold=self.thresholds.get(name), top_score=float(top) if np.isfinite(top) else None,
                    count_mode="partial" if n < eligible or unknown else "exhaustive")
            return dict(eligible_ids=eligible, eligible_files=files, unknown_time_rows=unknown, metrics=metrics)
        return {"global": summarize(same | cross, np.fmax(*self.best), sum(self.unknown)),
                "same_album": summarize(same, self.best[0], self.unknown[0]),
                "cross_album": summarize(cross, self.best[1], self.unknown[1])}
