/**
 * 单文件打包版一致性测试
 *
 * 作用：验证 build-single.mjs 的页面清单与项目实际页面一致、
 *       打包产物存在且包含全部页面、publish 目录与源码同步
 * 对应计划：01-前端项目测试计划 L6「单文件版专项」
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '../../../');

const EXPECT = [
  'index', 'xiaoshitan', 'taohuayuan', 'loushiming', 'ailianshuo', 'chengtiansi',
  'sanxia', 'dazhongshushu', 'baitifang', 'wenjian', 'wenmai', 'wanjuan',
  'shequ', 'mine', 'bang', 'users', 'settings', 'shilu', 'videos', 'teacher',
];

const buildSrc = fs.readFileSync(path.join(ROOT, 'build-single.mjs'), 'utf8');

function pagesInBuild() {
  const m = buildSrc.match(/const\s+PAGES\s*=\s*\[([\s\S]*?)\]/);
  assert.ok(m, 'build-single.mjs 未找到 PAGES 数组');
  return [...m[1].matchAll(/'([a-zA-Z0-9_]+)'/g)].map((x) => x[1]);
}

test('build-single.mjs 的 PAGES 与项目页面清单一致', () => {
  const pages = pagesInBuild();
  assert.equal(pages.length, EXPECT.length,
    `PAGES 数量 ${pages.length}，期望 ${EXPECT.length}`);
  for (const p of EXPECT) {
    assert.ok(pages.includes(p), `PAGES 缺少页面：${p}`);
  }
});

test('项目根目录不存在多余的未打包页面', () => {
  const pages = pagesInBuild();
  const htmlFiles = fs.readdirSync(ROOT)
    .filter((f) => f.endsWith('.html') && f !== 'gushuge.html')
    .map((f) => f.replace(/\.html$/, ''));
  for (const f of htmlFiles) {
    assert.ok(pages.includes(f), `页面 ${f}.html 未纳入打包清单`);
  }
});

test('单文件产物存在且包含全部页面', () => {
  const p = path.join(ROOT, 'gushuge.html');
  assert.ok(fs.existsSync(p), '缺少构建产物 gushuge.html');
  const src = fs.readFileSync(p, 'utf8');
  for (const name of EXPECT) {
    assert.ok(src.includes(`"${name}":`), `单文件版缺少页面键：${name}`);
  }
  assert.ok(src.includes('__gushiStore'), '单文件版缺少统一存储代理');
  assert.ok(src.includes('postMessage'), '单文件版缺少外层路由通信');
});

test('publish 目录与根目录页面保持一致', () => {
  const pub = path.join(ROOT, 'publish');
  assert.ok(fs.existsSync(pub), '缺少 publish 发布目录');
  for (const name of EXPECT) {
    const a = path.join(ROOT, name + '.html');
    const b = path.join(pub, name + '.html');
    assert.ok(fs.existsSync(b), `publish 缺少 ${name}.html`);
    assert.equal(fs.statSync(a).size, fs.statSync(b).size,
      `${name}.html 与 publish 版本大小不一致（未同步）`);
  }
});
