# 运维手册：备份、恢复与重启自愈

> 建立：2026-11-17（线B 运维批次）。面向"出事了照着做"的场景，命令都可直接复制。
> 背景与取舍见 `PROJECT_LOG.md` 2026-11-17 条目；日常开发流程见 `DEVELOPMENT.md`。

## 0. 一分钟速查

| 要做什么 | 命令 |
| --- | --- |
| 立刻备份一次 | `make backup`（Windows 无 make 时：`bash scripts/backup.sh`） |
| 恢复演练（不动生产库） | `make restore`（`bash scripts/restore.sh`） |
| 看备份是否在跑 | `docker compose logs -f backup` |
| 看有哪些备份 | `ls -lt backups/ \| head` |
| 全栈状态 | `docker compose ps` |
| 就绪检查 | `curl -s http://127.0.0.1:8000/health/ready` |

## 1. 每日备份

**谁在跑**：compose 里的 `backup` 服务，和 `postgres` 用同一个镜像
（`pgvector/pgvector:pg16`）——`pg_dump` 版本必须与服务器一致，否则会报
"server version mismatch"。

**节奏**：容器启动先备份一次，之后每 `BACKUP_INTERVAL_SECONDS` 秒一次（默认 86400 = 24 小时）。
不用 cron 是因为 postgres 官方镜像不带 cron，单实例下这个循环够用；不追求整点对齐。

**产物**：宿主机 `./backups/`（`.gitignore` 已排除）

- `lab_backup_<UTC 时间戳>.dump`：`pg_dump -Fc -Z 6` 的 custom 格式
- 同名 `.sha256`：恢复前校验用

**保留**：`BACKUP_RETENTION_DAYS` 天（默认 14），更早的 `.dump` 与 `.sha256` 一起清理。

**手动补一次**：

```bash
make backup
# 或（Windows 本机没有 make）
bash scripts/backup.sh
```

两个入口都会转进 `backup` 容器执行，保证客户端版本与服务器一致。

## 2. 恢复演练（默认，安全）

演练**不碰生产库**：还原到临时库 `lab_restore_check`，对账后删除。

```bash
make restore                      # 用最新一份备份
make restore FILE=backups/lab_backup_20261117T045437Z.dump
bash scripts/restore.sh backups/lab_backup_20261117T045437Z.dump --keep   # 保留临时库自查
```

脚本做四件事：

1. 校验 `.sha256`（老备份没有校验文件时提示后跳过）
2. `pg_restore -l` 读清单，确认备份文件本身可解析
3. 还原到临时库（`--no-owner --no-privileges`，避免角色差异报错）
4. 对账：`users / documents / document_chunks / conversations / messages / wiki_pages`
   行数与源库一致、`alembic_version` 一致、`vector` 扩展存在

任一项不一致 → 退出码非 0，输出 `不一致` 行。**建议每周跑一次**，确认备份真能还原。

## 3. 灾难恢复（真还原到生产库）

> ⚠️ 这一步会覆盖当前数据库。动手前先 `make backup` 留一份"出事现场"。

```bash
# 1. 停掉写入方，保留 postgres
docker compose stop app celery-worker celery-beat nginx

# 2. 覆盖生产库（在 backup 容器里做，pg_restore 版本与服务器一致）
docker compose run --rm -T backup bash -lc '
  dropdb --if-exists lab_management &&
  createdb lab_management &&
  pg_restore --no-owner --no-privileges -d lab_management /backups/lab_backup_xxx.dump
'

# 3. 迁移到最新结构（备份可能来自旧版本）
docker compose run --rm --no-deps app alembic upgrade head

# 4. 恢复服务
docker compose start app celery-worker celery-beat nginx
docker compose ps
```

恢复后抽查：登录、文献列表数量、随便点开一篇文献看分块是否在。

## 4. 崩溃自愈（restart 策略）

**策略**：`docker-compose.yml` 与 `docker-compose.production.yml` 里所有长驻服务
都是 `restart: unless-stopped`（nginx / app / celery-worker / celery-beat /
postgres / redis / backup / searxng / ollama / ollama-proxy / sandbox）。

**实测结论（2026-11-17，本机）**：

- 容器内进程崩溃/正常退出 → **会自动拉起**。演练：`docker exec lab-redis redis-cli shutdown nosave`
  之后 8 秒内 `RestartCount` 从 0 变 1、`StartedAt` 更新、`redis-cli ping` 返回 `PONG`。
- `docker kill <容器>` **不会**自动拉起：它被 Docker 记成"人工停止"，`unless-stopped`
  尊重人工意图。要验证自愈能力，别用 `docker kill`，用上面的进程内退出演练。

**引擎崩溃（Docker Desktop 挂掉）后**：

1. 重新打开 Docker Desktop，等引擎就绪；
2. `docker compose ps` 看服务是否自己回来（`unless-stopped` 在引擎重启后会恢复）；
3. 没回来的：`docker compose up -d`；
4. 数据都在命名卷里（`pgdata` / `redisdata` / `uploads`），引擎崩溃本身不丢数据。

**演练清单（低峰期做，约 3 分钟）**：

```bash
# 1. 策略普查：应全部输出 unless-stopped
for c in $(docker compose ps -q); do docker inspect --format '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' "$c"; done

# 2. 进程崩溃演练（以 redis 为例，无数据风险）
docker exec lab-redis redis-cli shutdown nosave
sleep 8
docker inspect --format 'RestartCount={{.RestartCount}} Status={{.State.Status}}' lab-redis
docker exec lab-redis redis-cli ping          # 期望 PONG

# 3. 引擎重启演练：退出 Docker Desktop 再打开，然后
docker compose ps                              # 期望全部 Up
curl -s http://127.0.0.1:8000/health/ready     # 期望 200
```

注意：`backup` 容器每次重启都会立刻再备份一次（幂等，只会多一个备份文件）。

## 5. 日常巡检（30 秒）

```bash
docker compose ps                                        # 有没有 exited / unhealthy
curl -s http://127.0.0.1:8000/health/ready               # db + redis 就绪
ls -lt backups/ | head -3                                # 最新备份时间是否 24h 内
docker compose logs --tail 50 backup                     # 备份是否报错
```

## 6. 踩过的坑

- **脚本必须是 LF**：CRLF 的 `.sh` 在容器里会报
  `set: pipefail: invalid option name`（2026-11-17 实际踩过）。`.gitattributes`
  已锁定 `*.sh text eol=lf`，改脚本别用会写 CRLF 的编辑器。
- **Git Bash 会改写容器内绝对路径**：`docker compose exec app ls /app/scripts`
  会被改成 `D:/Git/app/scripts`。要么加 `MSYS_NO_PATHCONV=1`，要么用相对路径
  （容器工作目录是 `/app`）：`docker compose exec app python scripts/run_agent_eval.py`。
- **`pg_dump` 版本必须与服务器一致**：宿主机或 app 镜像里装的客户端版本经常不匹配，
  所以备份/恢复一律跑在 `pgvector/pgvector:pg16` 的 `backup` 容器里。
- **别把 `docker compose stop` 和自愈搞混**：人工停止的容器不会自己回来，这是设计行为。
