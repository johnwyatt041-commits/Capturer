# Capture 跨网扫码传图服务端（Ubuntu 部署说明）

`share_relay.py` 是零第三方依赖的单文件纯内存临时中转服务（Python 3 标准库），默认仅监听本机 `127.0.0.1:8788`，挂在你现有的 Nginx / Caddy 443 端口下即可，**不需要在防火墙新开公网端口**。

## 销毁与安全机制
- **纯内存暂存**：图片绝不写入磁盘，进程退出或重启自动清空。
- **阅后即焚**：
  - 无人扫码：默认 5 分钟自动清理；
  - 首次真实 `GET` 访问（忽略 `HEAD` 预检）：倒计时 **60 秒**自动从内存彻底销毁（兼容微信内打开预览 + 长按保存）；
  - 客户端关闭二维码窗口或点「立即销毁」：主动调用 `DELETE` 立刻清除。
- **防滥用**：上传与删除必须带 `SHARE_UPLOAD_TOKEN`；下载链接为 192 位不可猜随机 Token；响应头禁用缓存与搜索引擎索引。

## 1. 上传文件并创建 systemd 服务（Ubuntu）

```bash
sudo mkdir -p /opt/capture-relay
sudo cp share_relay.py /opt/capture-relay/share_relay.py
```

生成随机上传密钥（记住它，稍后填进 Capture 客户端设置）：
```bash
openssl rand -hex 24
```

创建 `/etc/systemd/system/capture-relay.service`：
```ini
[Unit]
Description=Capture Ephemeral QR Share Relay
After=network.target

[Service]
Type=simple
User=www-data
Environment="SHARE_HOST=127.0.0.1"
Environment="SHARE_PORT=8788"
Environment="SHARE_UPLOAD_TOKEN=把这里换成刚才生成的随机密钥"
Environment="PUBLIC_BASE_URL=https://你的域名/share"
Environment="SHARE_IDLE_TTL=300"
Environment="SHARE_POST_ACCESS_TTL=60"
ExecStart=/usr/bin/python3 /opt/capture-relay/share_relay.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

启动并设为开机自启：
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now capture-relay
sudo systemctl status capture-relay
```

## 2. 复用现有 Nginx HTTPS（不新开公网端口）

在你现有站点的 `server { listen 443 ssl; ... }` 块中加入：

```nginx
location /share/ {
    proxy_pass http://127.0.0.1:8788/;
    client_max_body_size 20M;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Prefix /share;
}
```

重载 Nginx：
```bash
sudo nginx -t && sudo systemctl reload nginx
```

（如果使用 Caddy，只需在现有域名块里加一行 `handle_path /share/* { reverse_proxy 127.0.0.1:8788 }`。）

## 3. 在 Capture 客户端配置

打开「系统设置 → 通用与保存 → 跨网扫码传图服务器（可选）」：
- **中转服务器地址**：`https://你的域名/share`
- **上传密钥 (Token)**：填写上面的 `SHARE_UPLOAD_TOKEN`（客户端会使用 Windows DPAPI 加密保存）
