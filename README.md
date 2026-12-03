# Blog Pop

Blog Pop 是一个运行在本机的 Hugo 博客工作台。它使用 Python 标准库启动仅监听 `127.0.0.1` 的 Web 服务，并提供新建文章、封面管理、最近文章预览、收藏、友链和发布入口。

> 这个仓库是安装到现有 Hugo 博客中的工具集，不是包含博客内容的完整站点，也不是托管在公网的 Web 服务。

## 效果预览

![Blog Pop 博客工作台：新建文章与封面库](docs/screenshots/blog-pop.png)

Blog Pop 将原本分散在命令行和文件目录中的常用操作收进一个统一界面。你可以创建或更新文章、选择分类、管理和复用封面、预览并继续编辑最近文章，以及维护收藏和友链；完成内容后还可以直接触发博客发布流程。

界面采用高饱和配色、粗黑描边和错位阴影，保持轻松鲜明的 Pop 视觉风格，同时让主要操作区域清晰直接。

## 功能

- 新建普通文章以及 `book`、`movie`、`CS` 集合内容
- 上传、复用和移除文章封面
- 预览最近修改的 Markdown，并用 Typora 或自定义编辑器打开
- 从网页地址读取收藏信息并创建收藏
- 调用辅助脚本添加友链
- 本地 Hugo 构建检查后提交并推送博客
- 在 Linux/GNOME 应用列表中以独立窗口启动

## 环境要求

- Linux（桌面入口按 GNOME/XDG 环境编写）
- Python 3.9 或更高版本；服务端只使用 Python 标准库
- Bash、`curl`、`git`
- Hugo（仅“发布博客”功能需要）
- Typora（可选）；也可以通过 `BLOG_EDITOR` 指定其他编辑器
- Chrome Flatpak、Firefox 或其他支持 `xdg-open` 的浏览器之一

博客至少需要采用下列目录约定：

```text
your-hugo-blog/
├── content/
│   ├── posts/
│   └── star/              # 使用收藏功能时需要
└── static/img/
```

应用中的集合模板、收藏 front matter 和友链文件格式带有作者站点的约定。用于其他 Hugo 主题前，请先按自己的内容模型调整 `sh/new.sh`、`sh/star.sh` 和 `scripts/add_link.py`。

## 安装

先克隆工具仓库到博客目录之外：

```bash
git clone https://github.com/atindoc/blog-pop.git
cd blog-pop
```

然后把工具文件合并到你的 Hugo 博客根目录。请把示例路径替换成实际路径：

```bash
BLOG_ROOT=/path/to/your-hugo-blog
cp -a scripts sh desktop static "$BLOG_ROOT"/
cd "$BLOG_ROOT"
./sh/install-blog-pop-app.sh
```

安装脚本会生成 `~/.local/share/applications/blog-pop.desktop`，并把其中的启动脚本和图标路径改成当前博客的绝对路径。之后按 `Super` 键搜索 **BLOG POP** 即可启动。

不安装桌面入口也可以直接运行：

```bash
cd /path/to/your-hugo-blog
python3 scripts/blog_studio.py
```

浏览器访问 <http://127.0.0.1:8790>。

## 配置

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `BLOG_STUDIO_PORT` | `8790` | 修改本地监听端口 |
| `BLOG_EDITOR` | 自动查找 `typora` 或 `xdg-open` | 指定 Markdown 编辑器的可执行文件 |
| `BLOG_POP_NO_OPEN` | `0` | 设为 `1` 时只启动服务，不打开浏览器 |
| `XDG_RUNTIME_DIR` | `/tmp` | 日志和 PID 文件所在目录 |

示例：

```bash
BLOG_STUDIO_PORT=9000 BLOG_EDITOR=code ./sh/blog-pop-app.sh
```

运行状态会写入博客根目录的 `.blog-studio-state.json`。建议加入博客的 `.gitignore`：

```gitignore
.blog-studio-state.json
```

封面库位于 `static/img/cover-library/`，属于站点资源；是否提交到 Git 由你的站点管理方式决定。

## 发布按钮说明

“发布博客”会直接执行 `sh/pub.sh`，流程如下：

1. `hugo --gc --minify`
2. `git add -A`
3. 如有变更则创建 `post: YYYY-MM-DD HH:MM` 提交
4. `git push origin main`

这会提交博客工作区里的全部改动。首次使用前请确认当前分支、远程仓库和未提交文件都符合预期；如果你的默认分支不是 `main`，请修改 `sh/pub.sh`。

## 安全边界

- HTTP 服务固定监听 `127.0.0.1`，不要改成公网地址。
- 网页元信息抓取会访问你在收藏或友链表单中填写的网址。
- 应用可以创建、移动和删除博客内容文件；重要站点请使用 Git 或其他方式备份。

## 项目结构

```text
scripts/blog_studio.py         本地服务与工作台界面
scripts/add_link.py            友链抓取与写入
scripts/new_wizard.py          新建内容交互辅助
scripts/pick_inline.py         终端选择器
sh/blog-pop-app.sh             桌面启动入口
sh/install-blog-pop-app.sh     GNOME/XDG 桌面入口安装器
sh/new.sh                      新建文章与集合
sh/star.sh                     新建收藏
sh/link.sh                     添加友链
sh/pub.sh                      构建、提交与推送
desktop/blog-pop.desktop       桌面文件模板
docs/screenshots/blog-pop.png  项目效果预览
static/img/                    应用图标
```

## 卸载桌面入口

```bash
rm ~/.local/share/applications/blog-pop.desktop
```

这只移除应用列表入口，不会删除博客、封面或工具文件。

## 许可证

当前仓库尚未声明开源许可证。未经许可，不代表获得复制、修改或再发布代码的授权。
