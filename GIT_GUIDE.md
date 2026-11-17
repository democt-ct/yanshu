# Git 推送/拉取指南

> 两台电脑共用同一个 GitHub 仓库，记录各自的配置和操作方式，方便随时查阅。

---

## 仓库信息

| 项目 | 值 |
|------|-----|
| 远程地址 | `https://github.com/democt-ct/yanzhu.git` |
| 默认分支 | `main` |
| 认证方式 | HTTPS + Git Credential Manager |
| GitHub 用户 | `democt-ct` |
| 邮箱 | `3130701400@qq.com` |

---

## 电脑1（当前电脑）

### 环境

- **系统**：Windows
- **Git 凭据管理**：Git Credential Manager (GCM) 2.7.3
- **代理**：`http://127.0.0.1:7890`（需先开启代理软件才能访问 GitHub）

### 关键配置

```ini
# 全局 gitconfig (~/.gitconfig)
[user]
    name = democt-ct
    email = 3130701400@qq.com
[http]
    proxy = http://127.0.0.1:7890
[https]
    proxy = http://127.0.0.1:7890
```

### 日常操作

```bash
# 1. 确保代理软件已运行（Clash / v2ray 等，监听 7890 端口）

# 2. 拉取最新代码
cd D:\zhuomian\420
git pull

# 3. 提交并推送
git add .
git commit -m "描述你的改动"
git push

# 4. 查看状态
git status
git log --oneline -5
```

### 能否推送？

**可以。** 当前配置了 HTTPS 代理 + Git Credential Manager，只要：
1. 代理软件（端口 7890）正在运行
2. GCM 中已登录 GitHub 账号（首次推送时会弹出浏览器授权）

满足以上条件即可正常 push/pull。

---

## 电脑2

> 待补充：记录电脑2的系统、git 配置、代理方式等。

### 环境

- **系统**：[待填写]
- **Git 凭据管理**：[待填写]
- **代理**：[待填写]

### 关键配置

```ini
[待填写]
```

### 日常操作

```bash
[待填写]
```

---

## 常见问题

### push 报 `Failed to connect to github.com`

代理没开，或者代理端口不是 7890。先启动代理软件再试。

### push 报 `403 / Authentication failed`

Git Credential Manager 中的凭据过期或未授权。解决方法：
1. 打开 Windows 凭据管理器 → Windows 凭据
2. 找到 `git:https://github.com`，删除
3. 重新 `git push`，会弹出浏览器重新授权

### 两台电脑交替使用时的注意事项

1. **每次开始工作前先 `git pull`**，避免冲突。
2. 尽量在各自的分支上开发，完成后合并到 `main`。
3. 如果同时在 `main` 上改了同一个文件，pull 时会产生冲突，需要手动解决。
