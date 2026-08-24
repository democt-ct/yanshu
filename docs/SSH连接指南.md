# 新电脑 SSH 连接阿里云服务器指南

> 服务器 IP：`47.116.106.3` ｜ 用户：`root` ｜ 项目目录：`/opt/lab-management`

---

## 第 1 步：生成新密钥对

在**新电脑**的 PowerShell 或终端中执行：

```powershell
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\aliyun_420" -N '""'
```

执行后 `C:\Users\你的用户名\.ssh\` 目录下会生成两个文件：
- `aliyun_420` → 私钥（留在本机，不要发给任何人）
- `aliyun_420.pub` → 公钥（需要上传到服务器）

---

## 第 2 步：查看公钥内容

```powershell
type $env:USERPROFILE\.ssh\aliyun_420.pub
```

会输出类似这样的内容（单行）：

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx 你的电脑名
```

**复制这一整行。**

---

## 第 3 步：把公钥添加到服务器

新电脑目前还没法直接连服务器，需要先把公钥加进去。有以下两种方式：

### 方式 A：如果你还能操作之前的电脑

在**旧电脑**上执行（替换成你复制的公钥内容）：

```bash
ssh aliyun-420 "echo '粘贴你的公钥内容' >> /root/.ssh/authorized_keys"
```

### 方式 B：找人帮忙

把第 2 步复制的公钥发给能连服务器的人，让他在服务器上执行：

```bash
echo '粘贴你的公钥内容' >> /root/.ssh/authorized_keys
```

### 方式 C：通过 Reasonix 添加（如果你在用这个 AI 工具）

直接把公钥内容发给我，我来帮你加到服务器上。

---

## 第 4 步：配置 SSH 别名

公钥添加成功后，在新电脑上执行：

### 创建 SSH 配置文件

```powershell
notepad "$env:USERPROFILE\.ssh\config"
```

### 写入以下内容

```
Host aliyun-420
  HostName 47.116.106.3
  User root
  IdentityFile ~/.ssh/aliyun_420
  StrictHostKeyChecking accept-new
```

保存并关闭。

---

## 第 5 步：测试连接

```powershell
ssh aliyun-420
```

第一次连接会提示确认主机指纹，输入 `yes` 即可。成功后输入 `exit` 退出。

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

---

> ⚠️ 私钥文件 `aliyun_420` 等同于服务器密码，不要发给任何人，不要上传到网盘或 Git。
