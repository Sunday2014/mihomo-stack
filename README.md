# mihomo-stack

[mihomo](https://github.com/MetaCubeX/mihomo)（Clash Meta 内核）+ 自带网页管理面板，Docker Compose 一键部署。

一条命令得到：一个带访问认证的代理端口，和一个用来选节点、管订阅的网页面板。适合放在家里的常驻机器或 NAS 上，给局域网里的手机、电脑、电视盒子共用。

![面板截图](docs/panel.png)

<sub>截图来自一套使用占位节点的演示部署（节点指向本机空端口，所以延迟是 1 ms、「出口 IP」显示获取失败）；真实订阅下这里会显示各节点的实际延迟与当前出口 IP。</sub>

## 它解决什么

- **节点选择不用改配置文件**：网页上按地区分组看节点、测延迟、点一下切换。
- **订阅管理不用碰 YAML**：粘贴订阅链接即添加，可重命名、刷新、删除，自动热重载。
- **两个测速口径**：「真实延迟」是经节点完成一次完整请求；「TCP 握手」是到机场入口机房的往返，与 Clash 客户端的数字同口径。
- **出口 IP 可信**：面板会校验查 IP 的那条连接确实经过了所选节点，直连时会明确标「未走节点」。
- **安全默认值**：控制接口有随机 secret 且不对宿主机开放；代理端口默认带访问认证，局域网免认证；面板可设登录密码。

## 快速开始

要求：一台装了 Docker（含 Compose v2）的 Linux 机器，能拉取 Docker Hub 上的 `metacubex/mihomo` 镜像。面板镜像在部署时由本仓库的 `panel/` 目录本地构建。

```bash
git clone https://github.com/Sunday2014/mihomo-stack.git
cd mihomo-stack
bash deploy.sh
```

`deploy.sh` 会依次：生成 `.env` 和 `mihomo/config.yaml`、写入随机 secret 和代理密码、构建并启动容器、等待面板就绪，最后打印访问地址。

打开 **http://<设备IP>:9091** → 「订阅管理」→ 粘贴机场订阅链接 → 节点出现后点选即可。

局域网设备的代理设置填 **http://<设备IP>:7897**（HTTP 与 SOCKS5 同端口）。因为来源是局域网地址，不需要输入密码。

### 先改两处再部署（推荐）

复制 `.env.example` 为 `.env` 并编辑：

```bash
cp .env.example .env
```

| 变量 | 默认 | 说明 |
|---|---|---|
| `PANEL_password` | 空 | 面板登录密码。**留空 = 任何能访问该端口的人都能控制你的代理**，建议设置 |
| `PANEL_PORT` | `9091` | 面板端口 |
| `PANEL_BIND` | `0.0.0.0` | 面板监听地址。只经反向代理访问时改成 `127.0.0.1` |
| `MIXED_PORT` | `7897` | 代理端口（宿主机侧） |
| `PROXY_AUTH` | `yes` | 是否给代理端口加认证（密码自动生成） |
| `SUBSCRIPTION_URL` | 空 | 可选：部署时直接写入第一条订阅 |
| `SUBSCRIPTION_NAME` | `airport1` | 上面那条订阅在配置里的名字 |

改完再执行 `bash deploy.sh`。

## 面板功能

- **策略组**：`PROXY`（手动选择）与 `AUTO`（自动选延迟最低的节点，带 50ms 容差防抖动）。
- **模式切换**：规则 / 全局 / 直连。
- **按订阅过滤**：只看某个订阅的节点，或显示全部。
- **订阅管理**：添加、重命名、重新拉取、删除；点击订阅卡片可展开它的节点列表。删除订阅会同时清掉它的本地缓存，同名重新添加时会重新拉取节点。
- **写配置前先校验**：面板每次改写 `config.yaml` 前都会按 mihomo 的严格口径解析一遍（重复键、重复引用都会被拒绝），写不进去就报错，不会留下让 mihomo 无法加载的配置。
- **实时速率与连接数**：基于 mihomo 的连接列表做差值统计，不产生额外代理流量。

## 目录结构

```
.
├── deploy.sh                  # 一键部署入口
├── docs/panel.png             # README 配图
├── docker-compose.yml
├── .env.example               # 配置模板（复制为 .env）
├── mihomo/
│   └── config.example.yaml    # mihomo 配置模板
├── panel/
│   ├── Dockerfile
│   ├── server.py              # 面板后端（Python 标准库，无第三方依赖）
│   ├── index.html             # 面板页面
│   └── login.html
└── scripts/
    └── init.sh                # 首次初始化（deploy.sh 会调用）
```

部署后产生的 `mihomo/config.yaml`、`mihomo/providers/`、`.env` 含订阅链接和密码，已在 `.gitignore` 中排除。

## 安全说明

- **控制接口（9090）不发布到宿主机**，只有同一 Compose 网络里的面板容器能访问。面板从挂载的配置文件读取 secret，不需要在 `.env` 里重复配置。
- **代理端口**：`PROXY_AUTH=yes` 时，来自本机和私有网段（`10/8`、`172.16/12`、`192.168/16`）的连接免认证，其它来源需要用户名 `mihomo` 和自动生成的密码。
- **面板**：密码非空时，所有页面和接口都需要登录（Cookie 会话），也支持 HTTP Basic Auth 方便脚本调用。会话密钥在容器启动时生成，容器重启后旧会话失效。
- **不要把这些端口直接暴露到公网**。需要远程访问时，走 VPN 或带 HTTPS 与认证的反向代理。

### 想在别的设备上复刻

这个仓库本身不含任何个人数据。在新设备上部署后，在新设备的面板里重新添加订阅即可。如果想把现用的节点选择一起迁过去，只需要拷贝 `mihomo/config.yaml`（含订阅链接与密码，请通过安全渠道传输）。

## 常见问题

**部署后打不开面板**
先看日志：`docker compose logs mihomo panel`。如果提示 `bind source path does not exist`，说明还没有生成配置，执行 `bash scripts/init.sh` 后再 `docker compose up -d`。

**拉取不到镜像**
`metacubex/mihomo` 在 Docker Hub。国内网络可以先用可用的镜像加速地址拉取，再 `docker tag` 成 `metacubex/mihomo:latest`。

**面板显示节点延迟「超时」**
「真实延迟」模式下，测速要经节点完成一次完整请求，慢节点在 20 秒内没有返回就会标超时，不等于节点不可用。切到「TCP 握手」模式看入口是否可达。

**添加订阅后没有节点**
在「订阅管理」里点该订阅的「刷新」重新拉取。若订阅服务端要求特定的客户端标识，mihomo 自带的标识通常可以满足；仍然失败时请确认订阅链接本身有效。

**修改了 `.env`**
重新执行 `bash deploy.sh`。

**面板提示「拒绝写入：配置不是合法 YAML」**
这是保护机制：面板发现这次修改会让 `config.yaml` 无法被 mihomo 加载，所以没有写入，当前运行的配置不受影响。按提示里的行号检查 `mihomo/config.yaml`，或者删掉出问题的订阅后重新添加。

**删除订阅后又加了同名的，节点是最新的吗**
是。删除订阅会一并删除它的本地缓存文件，重新添加时会从订阅链接重新拉取。

**面板右上角的版本号、国旗显示**
节点名里的国旗来自订阅本身，系统缺少表情字体会显示成方框或字母，不影响功能。

## 说明

本项目只是 mihomo 的部署封装与一个管理界面，不提供任何节点或订阅服务。使用时请遵守所在地区的法律法规，以及你所使用订阅服务的条款。

## 致谢

- [MetaCubeX/mihomo](https://github.com/MetaCubeX/mihomo) — 代理内核
- [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat) — 地理位置规则数据

## License

MIT
