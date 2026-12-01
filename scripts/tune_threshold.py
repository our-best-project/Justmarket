"""換模型後重新校準聚類門檻：在 golden set 上掃 cosine 距離閾值，並比較 e5 的兩種前綴。

背景：multilingual-e5-large 的相似度分布比 BGE-M3 集中（e5 的 cosine 普遍偏高），
原本對 BGE 調出的 AGGLO_DISTANCE_THRESHOLD=0.35 不能直接沿用。本腳本：
  1. 讀雲端 notebook 輸出的 golden 語料向量（passage: 與 query: 兩組）
  2. 統計 golden set「同事件配對」與「不同事件配對」的 cosine 距離分布
  3. 對每個閾值跑正式聚類（dedup.assemble_events，含日期/ticker 閘門），算 pairwise P/R/F1
     - induced：全語料 4486 篇聚類後限縮到 golden（貼近正式管線，作為主要依據）
     - standalone：只聚 golden 篇
  4. 選 induced F1 最高的閾值；同分時取 F1 平原的中間值（對資料變動較穩）

閾值同時用在批內聚類與增量靠攏（pipeline.py），所以只有一個常數要改。

用法：
  python scripts/tune_threshold.py --vectors justmarket_e5_vectors.npz --out tune_result.json
  python scripts/tune_threshold.py --vectors ... --write-cache passage   # 另存 golden_eval 用的向量快取
"""
import argparse
import json
import os
import sys
from itertools import combinations
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.clustering.dedup import AGGLO_DISTANCE_THRESHOLD, assemble_events
from backend.clustering.golden_eval import GOLDEN_PATH, pairwise_prf
from backend.embedding.e5 import OUT_DIR as EMB_OUT
from backend.embedding.e5 import fetch_pending_articles

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

GRID = [round(x, 3) for x in np.arange(0.04, 0.401, 0.01)]


def pair_distance_stats(gold_groups, idx, vecs):
    same, diff = [], []
    ids = [i for g in gold_groups for i in g]
    group_of = {i: k for k, g in enumerate(gold_groups) for i in g}
    for a, b in combinations(ids, 2):
        d = 1.0 - float(np.dot(vecs[idx[a]], vecs[idx[b]]))
        (same if group_of[a] == group_of[b] else diff).append(d)
    q = lambda xs, p: float(np.percentile(xs, p))
    return {"same_event": {"n": len(same), "p10": q(same, 10), "median": q(same, 50), "p90": q(same, 90)},
            "diff_event": {"n": len(diff), "p01": q(diff, 1), "p05": q(diff, 5), "median": q(diff, 50)}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vectors", required=True)
    ap.add_argument("--out", default=None, help="結果 JSON 路徑")
    ap.add_argument("--write-cache", choices=("passage", "query"), default=None,
                    help="把該組向量寫成 backend/embedding/out/ 快取，供 golden_eval.py 使用")
    args = ap.parse_args()

    npz = np.load(args.vectors)
    golden = json.load(open(GOLDEN_PATH, encoding="utf-8"))
    gold_groups = [e["ids"] for e in golden["events"]]
    universe = {i for g in gold_groups for i in g}

    raw = fetch_pending_articles()
    gold_ids = [str(x) for x in npz["gold_ids"]]
    if gold_ids != [str(r.get("newsId")) for r in raw]:
        sys.exit("ABORT: 向量檔的 golden 語料順序與 data/cnyes_news_2026.json 不一致")
    articles = [{"id": r["newsId"], "title": r.get("title", ""), "date": r.get("date"),
                 "content": r.get("content", ""), "url": r.get("url", "")} for r in raw]
    idx = {a["id"]: k for k, a in enumerate(articles)}
    sub = [idx[i] for g in gold_groups for i in g]
    gold_rows = [articles[k] for k in sub]

    result = {"baseline_bge_threshold": AGGLO_DISTANCE_THRESHOLD, "grid": GRID, "prefixes": {}}
    for prefix in ("passage", "query"):
        vecs = npz[f"gold_{prefix}"].astype(np.float32)
        stats = pair_distance_stats(gold_groups, idx, vecs)
        rows = []
        for t in GRID:
            ev_ind, _ = assemble_events(articles, vecs, distance_threshold=t)
            ev_sa, _ = assemble_events(gold_rows, vecs[sub], distance_threshold=t)
            m_ind = pairwise_prf(gold_groups, [[m["article_id"] for m in e["members"]] for e in ev_ind], universe)
            m_sa = pairwise_prf(gold_groups, [[m["article_id"] for m in e["members"]] for e in ev_sa], universe)
            rows.append({"t": t, "induced": m_ind, "standalone": m_sa, "n_events_corpus": len(ev_ind)})
            print(f"[{prefix}] t={t:.2f}  induced P={m_ind['precision']:.3f} R={m_ind['recall']:.3f} "
                  f"F1={m_ind['f1']:.3f}  standalone F1={m_sa['f1']:.3f}  語料事件數={len(ev_ind)}", flush=True)
        best_f1 = max(r["induced"]["f1"] for r in rows)
        plateau = [r["t"] for r in rows if r["induced"]["f1"] >= best_f1 - 1e-9]
        best_t = plateau[len(plateau) // 2]
        result["prefixes"][prefix] = {"pair_distance": stats, "rows": rows, "best_f1": best_f1,
                                      "plateau": plateau, "best_t": best_t}
        print(f"[{prefix}] 同事件配對距離 中位數={stats['same_event']['median']:.3f}；"
              f"不同事件 p05={stats['diff_event']['p05']:.3f} 中位數={stats['diff_event']['median']:.3f}")
        print(f"[{prefix}] 最佳 induced F1={best_f1:.3f}，平原 {plateau}，建議閾值 {best_t}")

    if args.out:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print("結果：", args.out)

    if args.write_cache:
        os.makedirs(EMB_OUT, exist_ok=True)
        np.save(os.path.join(EMB_OUT, "embeddings.npy"), npz[f"gold_{args.write_cache}"].astype(np.float32))
        with open(os.path.join(EMB_OUT, "meta.jsonl"), "w", encoding="utf-8") as f:
            for r in raw:
                f.write(json.dumps({"article_id": None, "newsId": r.get("newsId"), "title": r.get("title"),
                                    "date": r.get("date")}, ensure_ascii=False) + "\n")
        print("已寫入 golden_eval 用的向量快取：", EMB_OUT)


if __name__ == "__main__":
    main()
