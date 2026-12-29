# Worker LibreTranslate (installed 2026-12-30, benchmark only, no traffic switch)

- Live worker found via main tunnel: <worker-ip> (4c/8GB). The
  172.236.139.74 worker in the task timed out on SSH from main and direct.
- `kb-libretranslate.service`: LibreTranslate 1.11.0, 127.0.0.1:5004
  internal only, load-only en,zh,bn, threads 2, ARGOS_INTRA_THREADS=1,
  ARGOS_INTER_THREADS=2, ARGOS_BEAM_SIZE=2, CPUQuota=200%, MemoryMax=2G,
  user kblibre, HOME=/opt/kb-libretranslate. Models: symlink to the
  worker's existing replaceable Argos packages (/opt/shop-worker/packages).
- `kb-libre-wrapper.service`: 127.0.0.1:5003, requires X-Worker-Token
  (token copied to /etc/kb-libretranslate.env mode 640, never printed),
  splits batch into 2 halves in parallel, semaphore caps upstream
  sub-calls at 2 (=2 cores, no oversubscription). Stateless, no cache.
- Main traffic NOT switched: main tunnel still forwards 5002/8788/8790
  only; Argos 5002, supplier 8788, panel 8790 untouched. To switch later:
  add `-L 127.0.0.1:5003:127.0.0.1:5003` to kb-worker-tunnel on main and
  point KBTRANSLATE_URL at http://127.0.0.1:5003 (token header already sent).
- Rollback/remove: `systemctl disable --now kb-libre-wrapper kb-libretranslate`
  then optionally `rm -rf /opt/kb-libretranslate /etc/kb-libretranslate.env
  /etc/systemd/system/kb-libre*.service && systemctl daemon-reload`.
  Argos keeps serving throughout; nothing else depends on Libre.
- Benchmark: `python3 /opt/kb-libretranslate/benchmark.py` on the worker.
  Results 2026-12-30: zh->en batch10 median Argos 0.60-0.63s vs Libre
  wrapper 1.79s (beam2; 1.90s beam4, direct unsplit 3.1s); en->bn batch10
  Argos 0.39-0.44s vs Libre 1.15s (beam2). Same Argos/Marian models, so
  quality is the same family; Libre sentence-splitting truncates some
  titles (e.g. fishing title ends "...rods. Load", bracelet drops "gift").

- 2026-12-30 4-core optimization: removed 2-core cap. CPUQuota=400%,
  --threads 4, ARGOS_INTER_THREADS=4 (INTER=1 was slower: zh batch10
  2.02s), wrapper splits batch10 into 4 chunks (KB_LIBRE_PARALLEL,
  default CPU count), MemoryMax 3G. Installer scales all of these by
  nproc. Benchmark batch10 median: zh->en 1.34s -> 0.70s, en->bn
  1.08s -> 0.60s; 2 concurrent batch10 = 1.12s. Queue timer draining.
