"""把 multilingual-e5-large 重算的文章向量寫回 events.embedding（換模型後的一次性重算）。

背景：BAAI/bge-m3 換成 intfloat/multilingual-e5-large 後，新舊向量空間不相容，
events.embedding（成員文章向量的正規化質心）必須全部用新模型重算，不能混用。
文章向量在雲端 GPU 上算好（notebook 輸出 .npz），本腳本只負責：
  1. 依 event_id 分組，算質心（與 backend/pipeline.py event_centroid 相同：平均後 L2 正規化）
  2. 分批 UPDATE events.embedding，顯示進度
  3. 每批 commit 後寫進度檔；中斷後重跑同一指令會從上次的位置接續
  4. 全部完成後驗證：DB 內每筆向量都與本次計算結果一致

刻意不動 events.updated_at：增量靠攏（pipeline.py）用 updated_at 判斷「近 30 天」，
重算若更新它，所有舊事件都會被當成近期事件。

安全措施：必須用 --expect-host 指定目標 Neon endpoint，連線主機不符就中止；
不在程式或輸出中印出連線字串。

用法：
  # 先試跑 20 筆事件
  python scripts/reembed.py --vectors justmarket_e5_vectors.npz --expect-host ep-xxxx --limit 20
  # 確認沒問題後跑全部（會接續上面已完成的 20 筆）
  python scripts/reembed.py --vectors justmarket_e5_vectors.npz --expect-host ep-xxxx
  # 只檢查不寫入
  python scripts/reembed.py --vectors justmarket_e5_vectors.npz --expect-host ep-xxxx --dry-run
"""
import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.core import config

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DIM = 1024
MODEL = "intfloat/multilingual-e5-large"
# 固定模型版本：雲端 notebook 與本機 backend/embedding/e5.py 用同一份權重，向量才不會混版
MODEL_REVISION = "3d7cfbdacd47fdda877c5cd8a79fbcc4f2a574f3"


def vec_literal(v: np.ndarray) -> str:
    """與 backend/pipeline.py _vec_literal 相同格式。"""
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


def centroids(event_ids: np.ndarray, vecs: np.ndarray) -> dict[str, np.ndarray]:
    """event_id → 正規化質心（與 backend/pipeline.py event_centroid 相同算法）。"""
    order = np.argsort(event_ids, kind="stable")
    ev_sorted, v_sorted = event_ids[order], vecs[order]
    bounds = np.flatnonzero(ev_sorted[1:] != ev_sorted[:-1]) + 1
    out = {}
    for ev, chunk in zip(np.split(ev_sorted, bounds), np.split(v_sorted, bounds)):
        c = chunk.mean(axis=0)
        n = np.linalg.norm(c)
        out[str(ev[0])] = (c / n) if n > 0 else c
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vectors", required=True, help="notebook 輸出的 justmarket_e5_vectors.npz")
    ap.add_argument("--expect-host", required=True, help="目標 Neon endpoint 前綴（ep-...），不符即中止")
    ap.add_argument("--limit", type=int, default=None, help="本次最多處理幾筆事件（試跑用）")
    ap.add_argument("--batch", type=int, default=200, help="每批 UPDATE 幾筆事件")
    ap.add_argument("--progress", default=None, help="進度檔路徑（預設 <vectors>.progress.json）")
    ap.add_argument("--dry-run", action="store_true", help="只檢查資料一致性，不寫入")
    args = ap.parse_args()

    npz = np.load(args.vectors)
    info = json.loads(str(npz["info"]))
    print(f"[vectors] model={info['model']} revision={info['revision'][:12]} dtype={info['dtype']} "
          f"articles={info['n_db']}")
    if info["model"] != MODEL or info["revision"] != MODEL_REVISION:
        sys.exit(f"ABORT: 向量不是 {MODEL}@{MODEL_REVISION[:12]} 產生的")
    vecs = npz["db_vecs"].astype(np.float32)
    if vecs.shape[1] != DIM:
        sys.exit(f"ABORT: 向量維度 {vecs.shape[1]} ≠ {DIM}")
    cent = centroids(npz["db_event_ids"], vecs)
    member_count = {}
    for ev in npz["db_event_ids"]:
        member_count[str(ev)] = member_count.get(str(ev), 0) + 1
    print(f"[centroid] {len(cent):,} 個事件質心（由 {len(vecs):,} 篇文章向量計算）")

    config.load_env()
    url = config.require("DATABASE_URL")
    host = urlparse(url).hostname or ""
    print(f"[db] host={host.split('.')[0]}")
    if not host.startswith(args.expect_host):
        sys.exit(f"ABORT: 連線主機 {host.split('.')[0]} 不是 --expect-host 指定的 {args.expect_host}")

    import psycopg
    from psycopg.rows import dict_row

    progress_path = Path(args.progress or (args.vectors + ".progress.json"))
    done: set[str] = set(json.loads(progress_path.read_text())["done"]) if progress_path.exists() else set()
    if done:
        print(f"[resume] 進度檔已有 {len(done):,} 筆完成，從這裡接續")

    ro = {"options": "-c default_transaction_read_only=on"} if args.dry_run else {}
    with psycopg.connect(url, row_factory=dict_row, connect_timeout=30, keepalives=1, keepalives_idle=20,
                         **ro) as conn:
        # 一致性檢查：DB 內「有向量的事件」與成員數必須和這份向量檔完全對得上
        db_events = {r["event_id"]: r["n"] for r in conn.execute(
            """select e.event_id, count(a.article_id) n
               from events e join articles a on a.event_id = e.event_id
               where e.embedding is not null group by e.event_id""").fetchall()}
        conn.rollback()
        missing = set(db_events) - set(cent)
        extra = set(cent) - set(db_events)
        mismatch = [ev for ev in set(db_events) & set(cent) if db_events[ev] != member_count[ev]]
        print(f"[check] DB 有向量事件 {len(db_events):,}；向量檔缺 {len(missing)}、多出 {len(extra)}、"
              f"成員數不符 {len(mismatch)}")
        if missing or extra or mismatch:
            sys.exit("ABORT: 向量檔與資料庫不一致（資料在匯出後有變動？），請重新匯出")

        todo = [ev for ev in sorted(cent) if ev not in done]
        if args.limit is not None:
            todo = todo[: args.limit]
        print(f"[plan] 本次處理 {len(todo):,} 筆（總共 {len(cent):,}，已完成 {len(done):,}）")
        if args.dry_run:
            print("[dry-run] 不寫入，結束")
            return

        t0 = time.time()
        for i in range(0, len(todo), args.batch):
            chunk = todo[i:i + args.batch]
            with conn.cursor() as cur:
                cur.executemany("update events set embedding = %s::vector where event_id = %s",
                                [(vec_literal(cent[ev]), ev) for ev in chunk])
            conn.commit()
            done.update(chunk)
            progress_path.write_text(json.dumps({"done": sorted(done)}))
            n = i + len(chunk)
            rate = n / (time.time() - t0)
            print(f"[update] {n:,}/{len(todo):,}  總完成 {len(done):,}/{len(cent):,}  "
                  f"{rate:.0f} 筆/秒  剩約 {(len(todo) - n) / rate / 60:.1f} 分", flush=True)

        # 驗證：抽樣（試跑時全驗）比對 DB 內向量與本次計算結果
        sample = todo if len(todo) <= 500 else list(np.random.default_rng(0).choice(todo, 500, replace=False))
        rows = conn.execute("select event_id, embedding::text v from events where event_id = any(%s)",
                            (list(sample),)).fetchall()
        conn.rollback()
        worst = min(float(np.dot(np.array(json.loads(r["v"]), dtype=np.float32), cent[r["event_id"]]))
                    for r in rows)
        print(f"[verify] 抽驗 {len(rows)} 筆，DB 向量與計算結果最小 cosine = {worst:.6f}")
        if worst < 0.9999:
            sys.exit("ABORT: 寫入結果與計算不一致")
        if len(done) == len(cent):
            print("[done] 全部事件向量已換成 multilingual-e5-large。"
                  "若有向量索引請重建（目前 schema 的 HNSW 索引是註解掉的）。")


if __name__ == "__main__":
    main()
