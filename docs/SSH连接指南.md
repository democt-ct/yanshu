# 新电脑 SSH 连接阿里云服务器指南

> 更新时间：2026-09-25

## 服务器信息

| 项目 | 值 |
| --- | --- |
| 公网 IP | `47.116.106.3` |
| SSH 用户 | `root` |
| 项目目录 | `/opt/lab-management` |
| 域名 | `https://313070.xyz` |
| 实例 | `i-uf67klvsq4tc340g8nz5`（Ubuntu 22.04，2C2G/40G） |

⚠️ **旧实例 `47.121.192.204` 已于 2026-08-07 到期下线**，连接超时先检查是不是还在用旧 IP。

服务器认证方式为公钥登录：`/root/.ssh/authorized_keys` 中目前只有一把公钥
（注释 `codex-420-aliyun`，对应私钥 `aliyun_420_ed25519`，保存在已配置好的电脑上）。
新电脑必须先走完下面第 1–3 步，把自己的公钥加进去才能连。

---

## 第 1 步：生成新密钥对

在**新电脑**的 PowerShell 中执行：

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\aliyun_420_ed25519" -N '""'
```

执行后 `C:\Users\你的用户名\.ssh\` 目录下会生成两个文件：

- `aliyun_420_ed25519` → 私钥（留在本机，不要发给任何人）
- `aliyun_420_ed25519.pub` → 公钥（需要上传到服务器）

## 第 2 步：查看并复制公钥

```powershell
type $env:USERPROFILE\.ssh\aliyun_420_ed25519.pub
```

输出是单行，形如：

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx 你的电脑名
```

**复制这一整行。**

## 第 3 步：把公钥添加到服务器

新电脑此时还连不上服务器，需要通过一台**已经能连服务器**的电脑代为添加。

在已配置好的电脑上执行（把引号内换成第 2 步复制的公钥内容）：

```powershell
ssh aliyun-420 "echo '粘贴新电脑的公钥内容' >> /root/.ssh/authorized_keys"
```

添加后在服务器上校验一下（应当看到新增的一行）：

```powershell
ssh aliyun-420 "cat /root/.ssh/authorized_keys"
```

> 如果没有任何一台电脑能连服务器，就只能去阿里云控制台用
> 「发送远程命令 / VNC」或重置密钥对的方式添加。

## 第 4 步：在新电脑配置 SSH 别名

```powershell
notepad "$env:USERPROFILE\.ssh\config"
```

写入以下内容后保存：

```sshconfig
# 实验室管理系统生产机（313070.xyz），项目在 /opt/lab-management
Host aliyun-420
  HostName 47.116.106.3
  User root
  IdentityFile ~/.ssh/aliyun_420_ed25519
  StrictHostKeyChecking accept-new
```

## 第 5 步：测试连接

```powershell
ssh aliyun-420
```

第一次连接会提示确认主机指纹，输入 `yes` 即可。成功后执行 `exit` 退出。

连上后进项目目录：

```bash
cd /opt/lab-management
```

---

## 常用命令速查

```bash
# 查看容器状态
docker compose -f docker-compose.production.yml ps

# 查看应用日志
docker compose -f docker-compose.production.yml logs --tail=100 app

# 重启全部服务
docker compose -f docker-compose.production.yml restart

# 重新构建并启动
docker compose -f docker-compose.production.yml up -d --build

# 执行数据库迁移
docker compose -f docker-compose.production.yml exec app alembic upgrade head
```

完整部署流程见 `docs/部署说明-阿里云.md`。

---

## 排障

| 现象 | 原因与处理 |
| --- | --- |
| `Connection timed out` | IP 错误（旧实例 `47.121.192.204` 已下线，必须用 `47.116.106.3`）；或阿里云安全组未放行 22 端口 |
| `Permission denied (publickey)` | 公钥没加进服务器 `authorized_keys`，或 `config` 里 `IdentityFile` 路径与实际私钥不符 |
| Windows 下私钥权限报错（`UNPROTECTED PRIVATE KEY`） | `icacls "$env:USERPROFILE\.ssh\aliyun_420_ed25519" /inheritance:r /grant:r "$env:USERNAME:F"` |

---

> ⚠️ 私钥文件 `aliyun_420_ed25519` 等同于服务器密码，不要发给任何人，
> 不要上传到网盘或 Git。本仓库文档只记录连接步骤，不含任何私钥。
