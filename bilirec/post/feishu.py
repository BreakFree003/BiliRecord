"""把 analysis.md 发成飞书文档，拿一个可直连的公开链接（与 B 站笔记同时发布）。

B 站 video 笔记这条链路不再是唯一载体（2026-12-05 用户裁定）：笔记一提交就把
正文同时发成飞书文档，链接回填到视频评论区；过审后同一场有两条载体，用户接受
(见 docs/post-pipeline.md 的笔记与飞书兜底一节)。**不要改回「等没过审再兜底」**。

这里只包一层 `~/.agents/bin/feishu-publish.mjs`(飞书开放平台导入任务):
凭据、图片补传、公开权限都在那个脚本里，本项目不重复实现飞书接口——两边各写
一份必然漂。本模块只做三件事：找 node、解析 stdout 的链接、把退出码翻译成
「算成功还是算失败」。

退出码契约(来自脚本本身):
- 0:全部完成,stdout 末行是文档 URL。
- 2:URL 已可用(文档确实建好了),但补图 / 设公开有一步失败,stderr 有细节。
  **算成功**,warning 一并带出——链接能给对方看，缺张图不该让整篇作废。
  但「设公开失败」与「补图失败」必须分得开：前者读者点开是无权访问,
  记在 `PublishResult.public=False` 上，由调用方通知人工(见 `_public_state`)。
- 1:没发出去,stderr 一句话说明原因。
"""

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .quill import extract_note_body

PUBLISH_SCRIPT = Path.home() / ".agents" / "bin" / "feishu-publish.mjs"

# 导入任务 + 补图轮询都在脚本里，单篇实测十几秒；给足余量但不无限挂住流水线。
DEFAULT_TIMEOUT = 300

_URL_RE = re.compile(r"https://[^\s\"']+")

# 脚本末尾那行可见性自述(见 `.mjs` 的 `publish()`)。退出码 2 把「补图失败」
# 和「设公开失败」混在一起，只能按这两句分开：前者是外观，后者读者打不开。
_PUBLIC_MARK = "互联网上拿到链接的人都能读"
_PRIVATE_FAIL_MARK = "设公开失败"


@dataclass
class PublishResult:
    """发布结果。`ok` 只看有没有 URL——有链接就是能发给对方看的成品。

    - `public`:链接是否真的对互联网公开。False = 文档建好了但外人点开是无权访问
      (1063003 之类),调用方要通知人工;None = 没调到脚本或判不出来。
    - `exit_code`:None = 前置条件不满足、根本没调脚本；其余是脚本退出码
      (负数 = 被信号杀)。据此区分「脚本失败」与「没跑起来」。
    """

    url: str | None = None
    exit_code: int | None = None
    error: str = ""
    warning: str = ""
    public: bool | None = None

    @property
    def ok(self):
        return bool(self.url)


def _last_url(text):
    """stdout 里的文档链接。脚本只打一行，但取最后一个更稳(前面可能有进度行)。"""
    matches = _URL_RE.findall(text or "")
    return matches[-1] if matches else None


def _decode(value):
    """超时 / 被信号杀时 `TimeoutExpired.stdout` 可能是 bytes,统一成文本。"""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _brief(text, limit=300):
    """错误原文缩写:**头尾各取一半**。

    脚本失败时人话在开头(`错误: <原因>`),JSON detail 在后。只取末尾会把
    「到底哪一步失败了」截掉，通知里只剩一坨 JSON 中段。
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]} … {text[-half:]}"


def _public_state(stderr):
    """从脚本的 stderr 判「链接是不是真的对互联网公开」；判不出来返回 None。"""
    stderr = stderr or ""
    if _PRIVATE_FAIL_MARK in stderr:
        return False
    if _PUBLIC_MARK in stderr:
        return True
    return None


def _discard(path):
    """删临时副本。清不掉只告警：残留的 `.trim.md` 会被当文本产物归档，但不该掀翻流程。"""
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        print(f"  临时副本清理失败({path.name}): {e}", file=sys.stderr)


def _write_temp_copy(src, text):
    """把改写后的正文写到同目录临时文件：脚本按**文件所在目录**找相对图片路径,
    换到 /tmp 会让相对引用的图全丢。后缀保持 `.md`(脚本按扩展名判类型)。

    写一半失败(磁盘满 / 目录只读)就地清掉半截文件——`publish_markdown` 的
    finally 那时还拿不到这个路径(赋值没完成)。
    """
    tmp = src.with_name(f".{src.stem}.trim{src.suffix}")
    try:
        tmp.write_text(text, encoding="utf-8")
    except OSError:
        _discard(tmp)
        raise
    return tmp


def _strip_note_header(text):
    """去掉 `analysis.md` 开头那块"重复"头部，只留话题正文。

    飞书文档自带标题行(`--title` 传的是稿件标题),再把 md 里的
    `# <房间标题> 深度分析` 导入一遍就出现两层标题 + 录制时间 + 直播间链接的
    三重重复(用户 2026-11-12 指出)。正文范围直接复用 `quill.extract_note_body`
    ——B 站笔记提交的就是那一段，尾部空行与结尾 `---` 一并去掉;**同一个口径
    只有一份实现**,别再写第三份。

    找不到 `## `(结构异常 / 纯文本)就原样发：宁可多几行抬头，也不发一份空文档。
    """
    body = extract_note_body(text)
    return body if body.strip() else text


def _salvaged(stdout, stderr, reason):
    """进程没走完(超时 / 被信号杀)但输出已经到手：捞到链接就照成功算。

    脚本是**先** `console.log(url)` 再补图再设公开，超时点常落在 URL 之后 ——
    文档已建甚至已公开，报失败会让下一轮再建第二篇(meta 幂等守卫只拦成功)。
    """
    out = _decode(stdout)
    err = _decode(stderr)
    url = _last_url(out)
    if url:
        return PublishResult(
            url=url,
            warning=f"{reason};已按已打印的链接算成功。stderr: {_brief(err)}",
            public=_public_state(err),
        )
    detail = _brief(err) or _brief(out) or "无输出"
    return PublishResult(error=f"{reason},且输出里没有链接: {detail}")


def publish_markdown(md_path, title=None, timeout=DEFAULT_TIMEOUT, trim_header=False):
    """把 markdown 发成飞书文档，返回 `PublishResult`(不抛异常)。

    发不出去是**业务失败**不是程序错误：调用方据此决定是通知人工还是继续
    走别的载体，不该让一次网络抖动把整场录播的处理掀翻。读不了源文件、写不了
    临时副本、缺 node、调用失败都翻译成失败结果。

    `trim_header=True` 时先剥掉 analysis.md 的重复头部(见 `_strip_note_header`);
    默认不剥，别的调用方(手工发别的 md)拿到的仍是原文。
    """
    path = Path(md_path)
    if not path.is_file():
        return PublishResult(error=f"文件不存在: {path}")
    if not PUBLISH_SCRIPT.is_file():
        return PublishResult(error=f"找不到发布脚本: {PUBLISH_SCRIPT}")
    node = shutil.which("node")
    if node is None:
        # LaunchAgent 的 PATH 里有 /opt/homebrew/bin(node 就在那儿);换成
        # 从终端手动跑才可能缺。宁可报「找不到 node」也不要静默跳过兜底。
        return PublishResult(error="PATH 里没有 node,无法调用 feishu-publish.mjs")

    upload_path = path
    try:
        if trim_header:
            try:
                # errors="replace":非 UTF-8 的一两个字节换成 U+FFFD 继续发,
                # 不能让 UnicodeDecodeError 穿透整场处理。
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                return PublishResult(error=f"读不了 {path.name}: {e}")
            try:
                upload_path = _write_temp_copy(path, _strip_note_header(text))
            except OSError as e:
                return PublishResult(error=f"写临时副本失败: {e}")

        cmd = [node, str(PUBLISH_SCRIPT), str(upload_path)]
        if title:
            cmd += ["--title", title]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return _salvaged(e.stdout, e.stderr, f"发布超时({timeout}s)")
        except OSError as e:
            return PublishResult(error=f"调用失败: {e}")
    finally:
        if upload_path != path:
            _discard(upload_path)

    stderr = proc.stderr or ""
    url = _last_url(proc.stdout)
    if proc.returncode < 0:
        return _salvaged(
            proc.stdout, stderr, f"发布进程被信号杀死(returncode={proc.returncode})"
        )
    if proc.returncode == 0 and url:
        return PublishResult(url=url, exit_code=0, public=True)
    if proc.returncode == 2 and url:
        return PublishResult(
            url=url,
            exit_code=2,
            warning=_brief(stderr),
            public=_public_state(stderr),
        )
    # 退出码 1,或退出码 0/2 但没解析出链接(脚本改过输出格式)——都算没发出去
    detail = _brief(stderr) or _brief(proc.stdout) or f"退出码 {proc.returncode}"
    return PublishResult(exit_code=proc.returncode, error=detail)
