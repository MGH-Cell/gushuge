/**
 * 页面静态质量测试
 *
 * 作用：不启动浏览器，直接检查 19 个页面 HTML 的结构性缺陷。
 * 覆盖：页面完整性、标题、内联脚本语法、id 重复、静态资源引用是否存在
 * 对应计划：01-前端项目测试计划 L1「静态与构建检查」
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '../../../');

const PAGES = [
  'index', 'xiaoshitan', 'taohuayuan', 'loushiming', 'ailianshuo', 'chengtiansi',
  'sanxia', 'dazhongshushu', 'baitifang', 'wenjian', 'wenmai', 'wanjuan',
  'shequ', 'mine', 'bang', 'users', 'settings', 'videos', 'teacher',
];

const read = (p) => fs.readFileSync(path.join(ROOT, p), 'utf8');

test('19 个页面文件均存在', () => {
  for (const name of PAGES) {
    assert.ok(fs.existsSync(path.join(ROOT, name + '.html')), `缺少页面：${name}.html`);
  }
});

test('每个页面都有非空 title', () => {
  for (const name of PAGES) {
    const html = read(name + '.html');
    const m = html.match(/<title>([\s\S]*?)<\/title>/i);
    assert.ok(m, `${name}.html 缺少 title`);
    assert.ok(m[1].trim().length > 0, `${name}.html 的 title 为空`);
  }
});

test('内联脚本语法可解析', () => {
  for (const name of PAGES) {
    const html = read(name + '.html');
    const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
    let m;
    let idx = 0;
    while ((m = re.exec(html)) !== null) {
      const code = m[1];
      if (!code.trim()) continue;
      idx++;
      try {
        new Function(code);   // 仅语法校验，不执行
      } catch (e) {
        assert.fail(`${name}.html 第 ${idx} 段内联脚本语法错误：${e.message}`);
      }
    }
  }
});

test('静态 DOM 内 id 不重复', () => {
  for (const name of PAGES) {
    const html = read(name + '.html');
    // 只检查静态 HTML 结构：剔除 script 内容，避免把 JS 里互斥分支的模板字符串误判为重复
    const dom = html.replace(/<script[\s\S]*?<\/script>/gi, '');
    const ids = [...dom.matchAll(/<[a-zA-Z][^>]*\sid="([^"]+)"/g)].map((x) => x[1]);
    const seen = new Set();
    const dup = [];
    for (const id of ids) {
      if (seen.has(id)) dup.push(id);
      seen.add(id);
    }
    assert.equal(dup.length, 0, `${name}.html 静态结构存在重复 id：${[...new Set(dup)].join(', ')}`);
  }
});

test('本地静态资源引用均存在', () => {
  for (const name of PAGES) {
    const html = read(name + '.html');
    const refs = [
      ...html.matchAll(/(?:src|href)="((?:assets|\.\/assets)\/[^"]+)"/g),
      ...html.matchAll(/url\(['"]?((?:\.\/)?assets\/[^)'"]+)['"]?\)/g),
    ].map((x) => x[1]);
    for (const ref of refs) {
      const p = path.join(ROOT, ref.replace(/^\.\//, ''));
      assert.ok(fs.existsSync(p), `${name}.html 引用了不存在的资源：${ref}`);
    }
  }
});
