# 在服务器上运行 frago

[English](server-deployment.md) · [返回 README](../README.zh-CN.md)

服务器上的 frago 是面向单主理人或受信任小团队的 7×24 云端 Agent OS。

它不是公有云多租户 SaaS：只有一个主人、一个令牌和一套机器凭据。

部署到服务器后，可以获得三项能力：

- **本机的 frago 把工作交给服务器上的 frago**（`frago remote`）
- **服务器把配方的页面展示给主人以外的人**
  （`frago recipe expose --public`、`--signed-in`、`--allow`）
- **已登录访客读取自己那份页面数据，或读取同一份共享数据**
  （`--each-their-own`、`--shared`、`frago user`）

除此之外不暴露任何东西。

```text
                    本机 frago（主理人）
                           │ SSH 隧道
                           ▼
  互联网 ──► nginx :443 ──► frago :8093 ──► 配方 / 数据 / 用户
               /app/ + /api/auth/      │
                                       └── 同一台机器上的 CLI 与智能体
```

进入细节之前先记住一件事：**服务器令牌等同于在这台机器上执行命令。** 它打开 `/api/file`（读写任意绝对路径）、`/api/agent`（启动智能体）与 `/api/recipes/<name>/run`（执行脚本）。

这里没有降权模式。

请像对待 SSH 密钥一样对待它，不要当成 API Key——这也是推荐用 SSH 隧道而不是公网端点访问控制面的原因。

## 四个区

服务器收到的每个请求都会先由 `frago.server.security.AccessZoneMiddleware` 分到四个区之一，然后才到达任何路由。

代码里四个区分别命名为 `local`、`public`、`identity` 与 `token`；落在集合之外的值会被拒绝，而不会被当成最宽松的那个区。

| 区 | 覆盖范围 | 需要什么 |
|---|---|---|
| **local** | 本机进程——CLI、回调进来的配方——以及仅在 `FRAGO_TRUST_LAN=1` 时加入的私有网络内其他设备 | 不需要；行为与个人安装一致 |
| **public** | 以 `public` 模式发布的配方在 `/app/<recipe>/…` 上的 `GET`/`HEAD` | 不需要，但只读，且页面配置会被过滤 |
| **identity** | 以 `identity` 模式发布的同一批页面，加上五个 `/api/auth/…` 端点（login、logout、password、me、pages） | 登录 Cookie；内容经过过滤，访客读取由门禁按其会话决定的数据槽 |
| **token** | 其他所有入口：全部 `/api`、`/ws`、`/viewer`、`/browser` 与 SPA | `Authorization: Bearer <token>` |

已登录访客**不是**降权后的主人。

他们只能到达已发布页面：`/api/file`、`/api/agent` 与 `/api/recipes/<name>/run` 都等同于在机器上运行代码，只有令牌能打开。

identity 区仅有的写入口是 `POST /app/<name>/run` 与 `POST /app/<name>/api/<mode>`，而且只对其被允许访问的页面生效。

有两个匿名入口，且都不属于认证调用：`POST /api/auth/login`，以及 `POST /api/teaming` 与它的 WebSocket `/api/teaming/ws`——跨机结对的配对门，配对码本身就是凭据，由路由而不是门禁判断配对码是否有效。

两者都按精确的「方法 + 路径」对注册，而不是按前缀注册，这样将来的端点不会意外加入匿名面。

登出、修改密码、`GET /api/auth/me` 与 `GET /api/auth/pages` 都要求存在有效会话。

local 区同时意味着三件事：对端地址是 frago 视为「本机」的地址；请求不携带任何代理转发头（`X-Forwarded-For`、`X-Real-IP`、`Forwarded`、`CF-Connecting-IP` 等）；**并且**它的 `Host` 与 `Origin` 头匹配本机，而不是外部 Web 源。

- **`Host` 校验（DNS Rebinding 防御）**：要求存在单个格式正确的 `Host` 头。在回环上，主机名必须是 `localhost` 或回环 IP 字面量（`127.0.0.0/8`、`[::1]`、`[::ffff:127.0.0.1]`），除非显式列入 `FRAGO_ALLOWED_HOSTS`。当 `FRAGO_TRUST_LAN=1` 对私有网络对端启用时，只接受回环主机、本机网卡的私有 IPv4 字面量或 `FRAGO_ALLOWED_HOSTS` 条目——任意域名都会被拒绝，这样局域网 DNS Rebinding 无法进入 local 区。
- **`Origin` 校验（CSWSH / CSRF 防御）**：不带 `Origin` 头的请求（CLI、`curl`、配方回调、同源子资源）被允许。带 `Origin` 时，`Origin: null`、重复的 `Origin` 头以及跨站来源都会被拒绝；回环调用方必须匹配目标 `Host` 的端口（或列入 `FRAGO_ALLOWED_ORIGINS`），已验证的本地 Chromium 扩展来源除外（`chrome-extension://<32 个小写字符>`，可用 `FRAGO_ALLOWED_EXTENSION_IDS` 进一步固定）。未通过 local 区 `Host`/`Origin` 校验的请求会记录日志并降级到其余区（`public` -> `identity` -> `token` -> `401` / WebSocket `4401`），因此携带有效 `Bearer <token>` 的合法自定义主机请求，或访问已发布 `/app/<public>/` 页面的请求仍可工作。
- **CORS 与 `/api/file` 写入加固**：CORS 默认只允许回环来源（`localhost`、`127.x.x.x`、`[::1]` 上的 `http`/`https`）与 Chromium 扩展来源（已移除 RFC1918 局域网通配；需要显式跨源前端时使用 `FRAGO_CORS_ORIGINS`）。`POST /api/file` 会解析符号链接，并拒绝写入 shell 启动文件、凭据/密钥路径、操作系统自启动目录、`.git/hooks` / `.git/config`、`data/` 之外的内部 `~/.frago/` 文件以及系统目录；设置 `FRAGO_FILE_WRITE_ROOTS`（以路径分隔符或逗号分隔的目录）可强制使用严格的写入白名单。

转发头校验决定了这个分区机制在已部署机器上是否站得住——同一台机器上的反向代理同样从 127.0.0.1 连接，没有转发头校验时，它从互联网转进来的所有请求都会继承主人的无条件信任。

这条规则只会把调用方从受信任移向不受信任，所以伪造请求头只会让发送方失去自己的权限，得不到任何好处。

但请求头列表终归是对别人软件的猜测，而且有些代理根本不在 HTTP 层转发——SSH 隧道、`docker -p`、socat，或没有写 `proxy_set_header` 的 nginx `proxy_pass`，都不会携带可供检查的头。

对 frago 来说，这样到达的访客与你在机器上直接敲 curl 没有区别。

**没有设置 `FRAGO_BEHIND_PROXY=1` 的部署属于已知不安全，而不只是尚未加固。** 这是实测结论，不是推测：通过一个普通 TCP 转发器，`POST /api/agent` 在没有要求令牌的情况下就到达了路由。

设置该变量后，frago 不再根据对端地址推断信任——已发布页面保持公开，其余一切都需要令牌，无论请求头里写了什么。

nginx 与 HAProxy 是两个需要留意的反代：除非你亲自写 `proxy_set_header` / `option forwardfor`，否则它们不会设置转发头。

Caddy、Traefik、Apache 与 Cloudflare 恰好默认会设置——但「因为别人默认安全所以安全」不是可以依赖的性质。

除非 `FRAGO_TRUST_LAN=1` 把私有网络加进来，「本机」只指回环。

frago 开箱绑定 `0.0.0.0`，`frago server status` 会显示当前监听地址——同一子网内的调用方可以连上它，但和任何远程调用方一样需要令牌。

2026-09-24 之前，私有网络默认算作本机，在办公室或咖啡馆子网里，这等于把主人的座位交给每一位邻居。

只在你实际信任的网络上开启——永远不要在服务器上开启。

## 服务端部署

**0. 安装 Linux 前置依赖。** 配方隔离默认强制执行内核级文件系统视图：macOS 使用自带的 `sandbox-exec`，Linux 使用 `bwrap`。

运行配方前先安装 bubblewrap：

```bash
sudo apt install bubblewrap     # Debian / Ubuntu
sudo dnf install bubblewrap     # Fedora
```

缺少 `bwrap` 时，配方会以 `NoBackend` 错误拒绝启动。

Windows 没有强制后端，只会给出警告。

**1. 告诉 frago 它运行在服务器上。** `src/frago/server/daemon.py` 默认绑定 `0.0.0.0`。

在服务器上，把绑定地址与信任开关固定写入 `EnvironmentFile`，避免重启或新开 shell 时丢失：

```bash
mkdir -p ~/.config/frago
cat > ~/.config/frago/server.env <<'EOF'
FRAGO_SERVER_HOST=127.0.0.1   # 只有反代可以打开套接字
FRAGO_TRUST_LAN=0             # 本来就是默认值；固定住，防止继承来的 =1 抵消它
FRAGO_BEHIND_PROXY=1          # 永不根据对端地址推断信任
EOF
chmod 600 ~/.config/frago/server.env
```

这是本页最有价值的几行配置，而且它们故意冗余。

第一条让互联网无法接触套接字，第二条让私有网络无法接触它，第三条保证即使前两条因故失效——代理配置错误、意料之外的容器网络、代理没有设置的请求头——匿名调用方唯一还能到达的，是你主动发布的页面。

**2. 用 systemd 运行并保持常驻。** 生成用户服务，然后挂上环境文件：

```bash
frago autostart enable
systemctl --user edit frago-server.service
```

在单元中加入这段覆盖配置：

```ini
[Service]
EnvironmentFile=%h/.config/frago/server.env
```

生成的单元以 `python -m frago.server.runner --daemon` 运行，带有 `Restart=always`、`MemoryHigh=6G`、`MemoryMax=8G`，以及自己的 `Environment=FRAGO_DAEMON_SPAWN_TOKEN=...`。

`frago autostart enable` 会校准该单元，并在之后运行时保留你的 `EnvironmentFile=` 与代理变量。

用 `frago autostart status` 查看状态。

允许用户服务在登出与重启后继续运行，然后启动它：

```bash
sudo loginctl enable-linger "$USER"
systemctl --user restart frago-server.service
systemctl --user status frago-server.service
journalctl --user -u frago-server.service -f
```

`frago server status` 与 `frago doctor` 会显示实际生效的绑定地址与配置。

**3. 生成令牌。**

```bash
frago server token           # 打印令牌；首次调用时创建
```

令牌保存在 `~/.frago/server-token`，权限 0600。

`--rotate` 会让所有持有旧令牌的远程端失效。

**4. 只发布应该公开的内容。**

```bash
frago recipe expose weekly_report --public
frago recipe exposed          # 每个页面谁能打开、读取谁的数据、接受什么操作
```

首次发布**必须说明谁可以打开页面**——`--public`、`--signed-in` 或 `--allow <account>`。

这里没有默认值：不带参数的 `frago recipe expose <name>` 会被拒绝并列出三种选择，因为敲下这条裸命令的人恰好还没做决定，而他过去得到的答案是范围最宽的那个。

`expose` 在执行前会打印这次暴露实际意味着什么：对应槽位是否声明了 `public` 块，以及即将变为可读的落点目录里有多少文件。

## 让访客登录

按上面的方式发布后，每位访客看到的都是相同字节，因为 public 区没有「人」的概念。

想让两位访客看到两套不同数据——一个记住每个人进度的训练器，一份每个人填写自己的表单——这是与「谁可以打开页面」相互独立的另一个决定。

暴露回答两个独立问题，把两者混在一起是这个系统过去最大的缺陷：

```bash
frago recipe expose kline_trainer --signed-in                     # 谁可以打开
frago recipe expose kline_trainer --signed-in --each-their-own    # 他们看到谁的数据（默认）
frago recipe expose dma_plan --allow a@x.com --allow b@x.com --shared   # 这两人读同一份数据
```

`--require-identity` 仍可作为 `--signed-in` 的旧拼写使用。

匿名请求访问需要登录的页面会得到 401。

登录后的访客拿到同一个页面，过滤强度与公开页面完全相同，读取的是门禁根据其会话算出的数据槽。

数据侧的两种答案对应物理上不同的文件，彼此不可到达：

| `reads` | 写入位置 | 谁拥有副本 |
|---|---|---|
| `own`（默认） | `~/.frago/users/<account id>/state/<recipe>.json` | 每个已登录账号一份 |
| `recipe`（`--shared`） | `~/.frago/app-state/<recipe>/<slot>.json` | 配方自己的槽位——路径里没有账号 |

`--shared` 在结构上就是只读的：这样的页面上没有人拥有自己的目录，所以无论配方标记了多少个 `@action` 模式，`/run` 都返回 404，页面的 `actions` 为空。

它与机器级共享数据（`shares` / `reads_common`）不同，后者说的是多个*配方*互相读取对方的数据。

### 门口

那个 401 是写给机器看的——它点名了一个访客既没有也不该拥有的令牌。

所以从浏览器到达的人会被转到登录页：`302` 到 `/app/<portal>/?next=<recipe>`，登录完成后门户会把他送回原本要看的页面。

哪一页充当门口由三个来源决定，顺序如下：

```bash
frago recipe expose frago_login_portal --public --portal   # 在 published.json 中注册
export FRAGO_LOGIN_PORTAL=frago_login_portal               # 或覆盖；空字符串表示关闭
```

运维方覆盖优先，包括空值——空值会关闭跳转并恢复普通 401。

否则使用通过 `--portal` 注册的页面，`frago recipe exposed` 会显示它。

最后才回退到历史默认名 `frago_login_portal`，这样从未注册过门户的部署保持原有行为。

门户是你自己写的配方，不是 frago 随包提供的东西，而且它本身必须以 `public` 模式发布——没人能打开的门不是目的地，只是第二个 401。

只允许注册一个页面作为门口；第二次尝试会指出当前门户并拒绝。

有四个条件约束跳转，每个都堵住一种误导方式：只对顶层 HTML 导航生效（`Accept: text/html`，GET 或 HEAD），这样页面自己的 `fetch` 仍会收到 JSON，而不是登录表单；只对 identity 模式已发布页面生效，避免其他原因的拒绝被伪装成「你应该登录」；永远不跳转门户自身，也不跳转无法匿名读取的门户，这两种都会造成循环；目标始终是本机站点上的路径。

响应携带 `no-store`，因为该地址返回什么取决于谁在问。

没有注册步骤：某个地址第一次被使用时，账号就以随请求带来的密码创建。

这是有意设计，并且带来两个无法修补的后果——**地址只是句柄，不是凭证**（没有人验证它，所以谁先用某个地址登录，谁就在这里持有它），以及**账号是否存在可以被探测**（新地址能登录，已知地址配错密码则不能）。

不要把有价值的东西挂在这样的身份上。

这里也没有找回密码流程；重置由你操作。

五个环境变量塑造这套机制。

前两个用来阻止账号表被脚本灌满：

```bash
export FRAGO_TRUSTED_PROXIES=127.0.0.1   # 相信哪些代理的转发头
export FRAGO_SIGNUP_GATE='pear-lamp-42'  # 新账号共用的注册口令
export FRAGO_PUBLIC_HTTPS=1              # 「访客通过 TLS 访问我」
export FRAGO_SESSION_TTL=604800          # 7 天，绝对过期，不滑动续期
export FRAGO_MAX_USERS=500               # 账号表硬上限
```

`FRAGO_TRUSTED_PROXIES` 是关键的一项，它与第 1 步的 `FRAGO_BEHIND_PROXY=1` 配套。

打开那个开关后，frago 拒绝猜测客户端是谁：除非你指明代理，按地址限流会直接声明自己不可用，而不是去数一个调用方可控的值——此时 `FRAGO_SIGNUP_GATE` 不再是可选项。

**这只在代理经由回环到达 frago 时有效**，第 1 步的 `FRAGO_SERVER_HOST=127.0.0.1` 正是为此准备。

代理在另一台机器上时，uvicorn 不会重写地址，所以那里应视为不存在按地址限流，并设置注册口令。

`FRAGO_PUBLIC_HTTPS=1` 表示你分发的地址是 `https://`。

设置后，通过明文 HTTP 到达的登录会被直接拒绝，而不是返回一个路径上任何人都能复制的会话 Cookie——这一点在这里很相关，因为 HTTPS 旁路（`FRAGO_SSL_CERTFILE`/`FRAGO_SSL_KEYFILE`）会让 8093 端口继续开着，而同站不同协议不算跨站，`SameSite` 在那里保护不了任何东西。

注册口令放在请求体里传输，永远不要放进 URL：URL 会进入代理访问日志、浏览器历史与 `Referer`。

分享时把口令放在链接旁边，不要塞进链接里。

## 账号运维

`frago user` 是主人查看已登录人员的入口。

它不是 `frago whoami`（本机 frago 自己的云端账号），也不是 `frago session`（本机上的智能体会话记录）。

```bash
frago user list                    # id ↔ 邮箱，每行都标记为未验证
frago user list --recent           # 按最近活跃排序
frago user passwd <id|email>       # 隐藏输入；同时让此人在所有地方退出
frago user passwd <id|email> --temporary   # 发放临时密码，只打印一次，对方必须替换
frago user disable <id|email>      # 下次请求即生效，不等会话过期
frago user enable  <id|email>
frago user session list            # 当前在线会话
frago user session revoke <session-id>   # 提前终止一次登录
```

`--temporary` 是为别人重置密码的路径：本机生成密码并只打印一次；在持有人替换它之前，该账号只能到达两件事——自己是谁，以及替换密码的表单。

任何页面都打不开，连页面列表也不行。

你不能自己输入临时密码：这条路径从网页控制台调用，因为命令行参数会出现在 argv 中，`ps -ww` 会让机器上所有其他账号看见。

有四件事值得在需要之前了解：

- **密码只在提示符处输入。** 没有 `--password` 参数：命令行参数会被机器上所有其他账号通过 `ps -ww` 看到，还会留在 shell 历史里。
- **修改密码会让该账号在所有地方退出。** 这是设计目的而非副作用——在没有找回流程的情况下，重置就是处理被盗 Cookie 的方式，如果保留在线会话，就处理不了。
- **禁用是暂停，不是删除。** 账号 id 同时也是此人数据槽的目录名；删掉记录会让数据成为孤儿，并交给下一个用同一地址登录的人。
- **列表里的会话 id 是哈希，不是 Cookie。** 打印它无法让人登录；它是 `revoke` 的参数。

所有这些由两个文件承载——`~/.frago/users.json`（0600）与 `~/.frago/login-sessions/`（0700，每次登录一个文件）。

两者都受启动时的权限修复保护。

删除会话目录会让所有人退出登录，不会破坏其他东西。

## 反向代理

只让一个前缀通过，其余一切在边缘返回 404：

```nginx
# 每个客户端地址一个桶。5r/m 对人类输入密码很宽裕，
# 对脚本则是灾难：登录是唯一会让本服务器计算 scrypt 哈希并写两个文件的匿名请求。
limit_req_zone $binary_remote_addr zone=frago_login:10m rate=5r/m;
# 页面加载是廉价的磁盘读取，这一项只关心流量体积。
limit_req_zone $binary_remote_addr zone=frago_pages:10m rate=30r/s;

server {
    listen 443 ssl;
    server_name recipes.example.com;

    # ssl_certificate ... ;
    # ssl_certificate_key ... ;

    location /app/ {
        limit_req zone=frago_pages burst=60 nodelay;
        proxy_pass http://127.0.0.1:8093;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # 仅 identity 模式页面需要。门禁只放行该前缀下五个精确路径
    # （login、logout、password、me、pages），其余一律 401，
    # 所以转发该前缀不会增加可达端点。
    location /api/auth/ {
        limit_req zone=frago_login burst=5 nodelay;
        proxy_pass http://127.0.0.1:8093;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location / {
        return 404;
    }
}
```

设置转发头不是可选的客套——服务器靠它知道这些请求不是本地的，也靠 `X-Forwarded-Proto` 知道应把会话 Cookie 标为 `Secure`。

请保留它们。

`limit_req` 是流量层，应该放在这里而不是 frago 内部：在边缘拒绝洪泛只花 nginx 一次比较，在 frago 里拒绝则每次尝试都要走一轮 Python 请求处理。

frago 自己的限制——按地址分桶、按账号退避、账号上限——假定上方存在这一层，用来防另一类东西：始终低于你愿意设置速率的耐心攻击者。

这样，互联网与机器之间有三层彼此独立的防线：代理只转发一个前缀，中间件只在一个区放行一种方法，已发布列表点名具体配方。

任何一层单独失效都不会泄露东西。

## 从自己的机器连过去

控制面留在公网之外。

通过 SSH 访问：

```bash
ssh -L 18093:127.0.0.1:8093 box
```

然后在本机执行：

```bash
frago remote add box --url http://127.0.0.1:18093 --token <token>
frago remote status box
frago remote send box "Run weekly_report and publish the output to /app/weekly_report"
frago remote chat box
```

`remote send` 向服务器的 PA 投递一份任务书并等待回复。

任务书要写成「结果 + 硬约束」，不要写成命令序列：远程 PA 会带着那台机器自己的钩子规则与知识来理解它，而且两边之中只有它知道那台机器上装了什么。

通过隧道时仍然需要令牌。

它阻止两台机器上任意其他账号操控智能体。

### 如果必须暴露控制面

优先使用隧道。

如果确实需要不经过隧道、只靠令牌访问，就给它单独一个虚拟主机和单独三个位置——`/api/pa/chat`、`/api/status`、`/ws`——不要更多。

永远不要把 `/api/` 作为前缀代理：`/api/file` 与 `/api/agent` 都在它下面。

```nginx
server {
    listen 443 ssl;
    server_name control.example.com;

    # 浏览器无法在 WebSocket 握手时设置请求头，所以令牌通过查询字符串传输——
    # 而 nginx 会完整记录 `$request`。记录这一行，等于把与 shell 访问等价的
    # 凭据写进日志管道。
    location /ws {
        access_log off;
        proxy_pass http://127.0.0.1:8093;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header X-Real-IP  $remote_addr;
    }

    location = /api/pa/chat { proxy_pass http://127.0.0.1:8093; proxy_set_header X-Real-IP $remote_addr; }
    location = /api/status  { proxy_pass http://127.0.0.1:8093; proxy_set_header X-Real-IP $remote_addr; }

    location / { return 404; }
}
```

持有这个令牌等同于在服务器上执行命令：它能打开 `/api/agent`、`/api/recipes/{name}/run` 与 `/api/file`。

请把它当作 SSH 密钥而不是 API Key——这也是隧道更合适的另一个原因。

## 已发布页面的边界

已发布页面会拿到自己的 `assets/`、槽位状态中的 `public` 块，以及平台分配给该配方的落点目录里的文件。

它的 `config.json` 带有 `apiBase: null` 与 `readOnly: true`，以及 `actions`——此页面可以触发的模式。

匿名侧连这个键都不会拿到。

**落点目录在哪里由服务器根据提问者算出**，绝不来自配方发布的任何内容。

按人页面的已登录读者拿到自己的目录；主人、公开页面的匿名读者以及共享读法上的所有人拿到的都是机器自己的目录，因为这三者看的都是本机运行产生的产物。

页面按文件名请求文件，答案在正确的根目录内解析；路径本身永远不会到达客户端，因此访客无法得知磁盘布局。

为个人机器编写的前端通常会调用 `${apiBase}/recipes/<name>/run` 与 `${apiBase}/file?path=…`。

这些调用会在服务器上运行脚本并读取磁盘任意路径，所以对访客关闭，调用会失败。

面向公众的配方会把结果算进自己的落点目录再渲染；前端检查 `readOnly`，并隐藏原本会提交内容的控件。

槽位状态不会整体发布，因为它经常包含绝对路径，有时还包含凭据。

请显式声明访客能看到什么：

```python
# 在 Recipe 子类内部调用（`from frago_recipe import Recipe`）
self.publish({
    "dataDir": str(out_dir),                  # 保持私有；定位文件不读它
    "public": {"title": "Q3 numbers"},        # 公开：页面被告知的内容
})
```

这里的约定是反转的，而不是过滤式的：配方声明哪些内容公开，除此之外什么都不离开机器。

靠键名猜测哪些字段安全，是那种「直到失效前都有效」的过滤器。

发布一个槽位只发布那一个槽位。

一个配方在 `default` 里放公开看板、在 `acme` 里放客户工作集，仍然是安全的。

identity 模式页面遵循同样的方式，只有一点不同：访客读取哪个槽位由服务器根据其会话决定，绝不根据请求里的任何内容。

一个账号拥有的所有东西都在同一棵子树下——`~/.frago/users/<account id>/state/<recipe>.json` 存放其槽位，`~/.frago/users/<account id>/data/<recipe>/` 存放为其运行产生的内容——并与配方自己的根目录分开，这样配方写自己的槽位时永远不会写到属于访客的文件上。

如果配方还没有为某位访客写过东西，这位访客会看到空状态，页面必须渲染空状态而不是崩溃。

## 指定访问与页面动作

`--allow` 把页面从「任何登录的人」收窄为一份账号列表。

不在列表上的人——无论是否登录——都会得到与页面从未发布相同的 401，因此拒绝本身不会成为探测页面是否存在的手段。

```bash
frago user list                                  # id ↔ 邮箱
frago recipe expose venture_ledger --allow <account-id> --yes
```

列表里放的是账号 id。

邮箱只作为查询便利被接受，而且必须已经有人用该邮箱登录过：这里不验证地址，所以写一个未认领的邮箱并不能授权给同事，只会把一张先到先得的票挂在公网上。

**重新运行 `expose` 只修改你点名的内容。** 不写 `--allow` 不会清空列表，修改 `--slot` 也不会悄悄重新打开页面。

放宽必须明说，每个放宽开关都有自己的词：

```bash
frago recipe expose venture_ledger --allow <id-b>      # 加上 Bob，保留其他人
frago recipe expose venture_ledger --deny  <id-a>      # 移除 Alice
frago recipe expose venture_ledger --only  <id-a> --only <id-b>   # 只有这两人
frago recipe expose venture_ledger --signed-in         # 去掉列表，向所有账号开放
```

`--force` 已移除，`--runnable` 也已移除。

`--force` 过去只用来抵消每次 `expose` 重写整条记录的副作用；改成增量修改后，没有东西需要抵消。

传入其中任何一个都会打印替代方案并以非零状态退出，不会被悄悄忽略。

### 页面动作由配方决定

页面有没有按钮，过去是一个暴露标志：`--runnable` 意味着*能看到的人就能按*，而按下会在本机用你的凭据运行。

同一个配方可以在一个页面上可运行、在另一个页面上不可运行，而它自己的源码对此没有任何说明。

现在这个答案放在配方上，放在方法本身上：

```python
@export                       # 其他模块可以调用；页面可以读取——只读
def mode_status(self): ...

@action                       # 页面可以触发；允许执行工作
def mode_save(self): ...

def mode_backfill(self): ...  # 未标记：仅主人可用
```

一个模式，一个级别。

「既导出又可被页面触发」不是一种状态：导出的模式按约定是只读的，页面通过 `POST /app/<name>/api/<mode>` 读取它，不需要按钮。

`recipe.md` 里的 `page_actions` 是已退役的写法；`frago recipe validate` 会点名它，并提示把标记移到方法上。

暴露仍然决定谁在看；配方决定可以向它请求什么。

两边都只能被对方的答案收窄，永远不能放宽。

在其他人可访问的页面上把某个模式标为 `@action` 之前，先权衡三件事：

**配方必须接收传给它的目录。** 一行代码，无需导入：

```python
data_dir = os.environ.get("FRAGO_RECIPE_DATA_DIR") or <its own old default>
```

没有这一行，每位访客的运行都会写入主人的目录，所有人共用一堆文件。

`frago recipe validate` 会拒绝在源码从未提及该变量的配方里使用 `@action` 模式，并在之后复查，防止有人把这一行改回去而页面仍保留权限。

**运行使用的是你的机器和你的凭据。** `FRAGO_SECRETS` 按配方索引，没有「属于谁」这一维度。

访客触发的运行持有你为该配方配置的一切。

所以问题不在于配方有没有缺陷——而在于它的源码是否值得你把按钮交给陌生人。

如果它会花钱或代表你行事——下单、发帖、发邮件、调用计费 API——永远不要标为 `@action`。

**文件系统路径默认在内核级隔离；凭据与网络没有。** Linux `bwrap` 与 macOS `sandbox-exec` 由 `frago.recipes.isolation` 强制执行；后端不可用时在 Linux 上是硬拒绝，而不是静默降级。

该隔离把写入限制在配方自己的落点目录与只读声明共享内。

它不隔离 `FRAGO_SECRETS`、出站网络访问，也不隔离通过 `uses_frago_cli` 授权的 `frago` CLI 调用。

如果某个模式会花钱或代表你行事，永远不要标为 `@action`。

页面看到的内容：带 `{"params": {"mode": "save", …}}` 的 `POST /app/<name>/run` 返回 202 `{"accepted": true}`，仅此而已——永远不返回配方的返回值，因为返回值经常携带绝对路径。

进度与结果从访客自己的目录读回，平台在那里维护 `data/run.json`（`running` / `done` / `failed`；该名称保留，配方不得写入）。

访客参数会被严格检查：未声明的键会被拒绝，`enum` / `max_length` / `pattern` / `min` / `max` 会被强制执行。

每人每页同一时间只能运行一次；第二次请求返回 409。

访客运行还有自己更小的并发上限，这样少数访客无法占满所有 worker，让主人的机器失去响应。

没有 `@action` 模式的配方返回 404——与页面从未发布时相同。

请求的模式不在其中时返回 403，并列出可用模式。

`--shared` 页面拒绝所有运行，返回 404。

请在代理层对 `/app/` 限流。

平台限制的是并发而不是频率，而该前缀下的每个请求都会启动一个进程，而不是读取文件。

已登录访客可以查询 `GET /api/auth/pages`，了解哪些页面属于自己。

它返回名称、标题以及每个页面接受的动作——永远不返回允许列表，那不是访客该知道的事。

## 上线前安全核对表

把域名指向这台机器之前，逐项核对下面六条：

- [ ] **配方隔离后端。** Linux 上 `which bwrap` 有结果，且 `frago recipe validate` 不报隔离错误；macOS 上存在 `sandbox-exec`。Windows 只会给出警告。
- [ ] **固定的服务端环境变量。** `FRAGO_SERVER_HOST=127.0.0.1`、`FRAGO_TRUST_LAN=0` 与 `FRAGO_BEHIND_PROXY=1` 已写入 `~/.config/frago/server.env`，并通过 `EnvironmentFile=` 加载，而不是只在 shell 里 export。
- [ ] **自启动与 linger。** 已执行 `frago autostart enable`、`frago autostart status` 与 `sudo loginctl enable-linger "$USER"`；`frago server status` 显示 `127.0.0.1:8093`。
- [ ] **令牌处理。** `frago server token` 像 SSH 密钥一样保存；`--rotate` 已准备好；控制面通过 SSH 隧道访问，或只通过控制面虚拟主机里的三个精确位置访问。
- [ ] **代理范围。** Nginx 只转发 `/app/` 与 `/api/auth/`，设置转发头并启用 `limit_req`；如果暴露了 `/ws`，已设置 `access_log off`。
- [ ] **暴露复核。** `frago recipe exposed` 显示每个页面的预期模式、`reads` 范围与动作；没有任何 `@action` 模式会花钱或代表你行事；启用登录时已设置 `FRAGO_TRUSTED_PROXIES` 与 `FRAGO_SIGNUP_GATE`；`frago doctor` 无异常。
