#!/usr/bin/env node
// E2E 用假飞书发布脚本：替代 ~/.agents/bin/feishu-publish.mjs。
//
// 真实调用形状（见 bilirec/post/feishu.py::publish_markdown）：
//   node <PUBLISH_SCRIPT> <markdown_path> [--title <稿件标题>]
//
// 行为：不联网、不碰飞书；把收到的 markdown 原样复制到
// BILIREC_E2E_FEISHU_OUT（文件路径，或已存在/以 / 结尾的目录），stdout 最后
// 打印固定飞书文档 URL（BILIREC_E2E_FEISHU_URL 可覆盖），退出码 0。
// journal（BILIREC_E2E_POST_JOURNAL）追加 source=fake_feishu, op=feishu_publish。

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const DEFAULT_URL = "https://feishu.cn/docx/E2EDocxE2E0001";
const PUBLIC_MARK = "文档已发布并设为公开：互联网上拿到链接的人都能读";

function parseArgs(argv) {
  let mdPath = "";
  let title = "";
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--title") {
      title = argv[i + 1] ?? "";
      i += 1;
      continue;
    }
    if (arg.startsWith("--title=")) {
      title = arg.slice("--title=".length);
      continue;
    }
    if (!mdPath) {
      mdPath = arg;
    }
  }
  return { mdPath, title };
}

function resolveOutPath(envValue, mdPath) {
  if (!envValue) return "";
  const resolved = path.resolve(envValue);
  let isDir = false;
  try {
    isDir = fs.existsSync(resolved) && fs.statSync(resolved).isDirectory();
  } catch {
    isDir = false;
  }
  if (isDir || envValue.endsWith("/") || envValue.endsWith(path.sep)) {
    fs.mkdirSync(resolved, { recursive: true });
    return path.join(resolved, path.basename(mdPath));
  }
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  return resolved;
}

function appendJournal(record) {
  const journal = process.env.BILIREC_E2E_POST_JOURNAL || "";
  if (!journal) return;
  fs.mkdirSync(path.dirname(path.resolve(journal)), { recursive: true });
  fs.appendFileSync(journal, JSON.stringify(record) + "\n", "utf8");
}

function main() {
  const { mdPath, title } = parseArgs(process.argv.slice(2));
  if (!mdPath) {
    process.stderr.write("fake_feishu: 缺少 markdown 路径\n");
    process.exit(1);
  }
  let text = "";
  try {
    text = fs.readFileSync(mdPath, "utf8");
  } catch (error) {
    process.stderr.write(`fake_feishu: 读 markdown 失败: ${error.message}\n`);
    process.exit(1);
  }
  const url = process.env.BILIREC_E2E_FEISHU_URL || DEFAULT_URL;
  let outPath = "";
  try {
    outPath = resolveOutPath(process.env.BILIREC_E2E_FEISHU_OUT || "", mdPath);
    if (outPath) {
      fs.writeFileSync(outPath, text, "utf8");
    }
  } catch (error) {
    process.stderr.write(`fake_feishu: 写 BILIREC_E2E_FEISHU_OUT 失败: ${error.message}\n`);
    process.exit(1);
  }
  const sha256 = crypto.createHash("sha256").update(text, "utf8").digest("hex");
  appendJournal({
    ts: Number((Date.now() / 1000).toFixed(3)),
    source: "fake_feishu",
    op: "feishu_publish",
    ok: true,
    request: {
      md_path: mdPath,
      title,
      bytes: Buffer.byteLength(text, "utf8"),
      sha256,
    },
    response: {
      url,
      out: outPath,
      bytes: Buffer.byteLength(text, "utf8"),
      excerpt: text.slice(0, 200),
    },
  });
  process.stdout.write(`${url}\n`);
  // 与真实脚本末尾的可见性自述对齐（feishu._public_state 只解析退出码 2 的 stderr）。
  process.stderr.write(`${PUBLIC_MARK}\n`);
  process.exit(0);
}

main();
