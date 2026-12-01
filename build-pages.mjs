// 构建 Cloudflare Pages 静态发布目录 dist/：
// 只复制公开页面与 assets，绝不把 server.py / data/dh.json / 测试与角色文档带上线。
// 运行：node build-pages.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const OUT = path.join(ROOT, 'dist');

// 公开站点页面（settings/users 是依赖 Python 后端的师者管理页，不随静态站发布）
const PAGES = [
  'index', 'xiaoshitan', 'taohuayuan', 'loushiming', 'ailianshuo', 'chengtiansi',
  'sanxia', 'dazhongshushu', 'baitifang', 'wenjian', 'wenmai', 'wanjuan',
  'shequ', 'mine', 'bang', 'shilu', 'videos', 'teacher',
];

fs.rmSync(OUT, { recursive: true, force: true });
fs.mkdirSync(OUT, { recursive: true });

for (const name of PAGES) {
  const src = path.join(ROOT, name + '.html');
  if (!fs.existsSync(src)) throw new Error('缺少页面：' + src);
  fs.copyFileSync(src, path.join(OUT, name + '.html'));
}

// 古画封面等静态资源
fs.cpSync(path.join(ROOT, 'assets'), path.join(OUT, 'assets'), { recursive: true });

// 静态托管没有 /api：调整首页文案并移除无法使用的师者设置入口
let index = fs.readFileSync(path.join(OUT, 'index.html'), 'utf8');
index = index.replace(
  '同步学习进度与学分，和同学一起读完每一篇。',
  '当前为静态体验版：账号与学习进度保存在本设备浏览器。'
);
index = index.replace(
  '学习进度保存在本设备；登录后可同步到云端。',
  '静态体验版：学习进度保存在本设备浏览器。'
);
index = index.replace(/<a href="settings\.html"[^>]*>设置<\/a>/, '');
fs.writeFileSync(path.join(OUT, 'index.html'), index);

// Cloudflare Pages 安全与缓存响应头
fs.writeFileSync(path.join(OUT, '_headers'), [
  '/*',
  '  X-Content-Type-Options: nosniff',
  '  Referrer-Policy: strict-origin-when-cross-origin',
  '  Permissions-Policy: camera=(), microphone=(), geolocation=()',
  '/assets/*',
  '  Cache-Control: public, max-age=31536000, immutable',
  '',
].join('\n'));

let files = 0, bytes = 0;
(function walk(dir) {
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, ent.name);
    if (ent.isDirectory()) walk(p);
    else { files++; bytes += fs.statSync(p).size; }
  }
})(OUT);

console.log(`OK dist/  pages=${PAGES.length + 1}  files=${files}  size=${(bytes / 1024 / 1024).toFixed(2)}MB`);
