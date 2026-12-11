// M-815 网页默认打开 PGS 字幕渲染脚本的单测：只在 GitHub Actions 里跑（node --test plugin/web-tests/pgsdefault.test.js）
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const pgs = require('../Jellyfin.Plugin.TranscodeOffload/Web/pgsdefault.js');

// localStorage 替身：和浏览器一样存字符串，没有的键 getItem 回 null
function memoryStorage(init = {}) {
  const m = new Map(Object.entries(init));
  return {
    map: m,
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => { m.set(k, String(v)); },
    removeItem: (k) => { m.delete(k); },
  };
}

// 只有写标记会抛 QuotaExceededError 的存储（模拟配额将满：改设置成功、加标记超额）
function markerQuotaStorage(init = {}) {
  const s = memoryStorage(init);
  return {
    map: s.map,
    getItem: s.getItem,
    removeItem: s.removeItem,
    setItem: (k, v) => {
      if (k === 'tow-pgs-default-v1') throw new Error('QuotaExceededError');
      s.setItem(k, v);
    },
  };
}

test('键名和 jellyfin-web 12.4 appSettings 一致，标记带版本号', () => {
  assert.equal(pgs.SETTING_KEY, 'subtitlerenderpgs');
  assert.equal(pgs.MARKER_KEY, 'tow-pgs-default-v1');
});

test('第一次（没有标记）：写成字符串 "true" 并写标记', () => {
  const s = memoryStorage();
  assert.equal(pgs.applyDefault(s), 'set');
  // browserDeviceProfile 用 appSettings.get('subtitlerenderpgs') === 'true' 判断，必须是字符串 "true"
  assert.equal(s.getItem('subtitlerenderpgs'), 'true');
  assert.notEqual(s.getItem('tow-pgs-default-v1'), null);
});

test('没有标记时，原来是 "false" 也写成 "true"（第一次遇到时推一次默认值）', () => {
  const s = memoryStorage({ subtitlerenderpgs: 'false' });
  assert.equal(pgs.applyDefault(s), 'set');
  assert.equal(s.getItem('subtitlerenderpgs'), 'true');
});

test('有标记：用户自己关掉后不改回', () => {
  const s = memoryStorage();
  assert.equal(pgs.applyDefault(s), 'set');
  s.setItem('subtitlerenderpgs', 'false'); // 用户在「设置 → 字幕」里关掉
  assert.equal(pgs.applyDefault(s), 'already');
  assert.equal(s.getItem('subtitlerenderpgs'), 'false');
});

test('有标记、设置被清掉（只剩标记）：也不再写', () => {
  const s = memoryStorage({ 'tow-pgs-default-v1': '1' });
  assert.equal(pgs.applyDefault(s), 'already');
  assert.equal(s.getItem('subtitlerenderpgs'), null);
});

test('清过缓存（标记和设置都没了）：再写一次', () => {
  const s = memoryStorage({ 'tow-pgs-default-v1': '1', subtitlerenderpgs: 'false' });
  s.map.clear();
  assert.equal(pgs.applyDefault(s), 'set');
  assert.equal(s.getItem('subtitlerenderpgs'), 'true');
});

test('没有 localStorage 或不是存储对象：什么也不做', () => {
  assert.equal(pgs.applyDefault(null), 'unavailable');
  assert.equal(pgs.applyDefault(undefined), 'unavailable');
  assert.equal(pgs.applyDefault({}), 'unavailable');
  assert.equal(pgs.applyDefault({ getItem: () => null, setItem: () => {} }), 'unavailable'); // 缺 removeItem
});

test('读写抛错（隐私模式、配额满）：不抛出；设置没写成就不留标记，下次再试', () => {
  const throwingGet = { getItem: () => { throw new Error('SecurityError'); }, setItem: () => {}, removeItem: () => {} };
  assert.equal(pgs.applyDefault(throwingGet), 'unavailable');

  const s = memoryStorage();
  const quota = { getItem: s.getItem, removeItem: s.removeItem, setItem: () => { throw new Error('QuotaExceededError'); } };
  assert.equal(pgs.applyDefault(quota), 'unavailable');
  assert.equal(s.getItem('tow-pgs-default-v1'), null);
});

test('设置写成功、标记写失败：原来是 "false" 就恢复成 "false"，不留标记', () => {
  const s = markerQuotaStorage({ subtitlerenderpgs: 'false' });
  assert.equal(pgs.applyDefault(s), 'unavailable');
  assert.equal(s.getItem('subtitlerenderpgs'), 'false');
  assert.equal(s.getItem('tow-pgs-default-v1'), null);
});

test('设置写成功、标记写失败：原来没有这个键就删掉', () => {
  const s = markerQuotaStorage();
  assert.equal(pgs.applyDefault(s), 'unavailable');
  assert.equal(s.map.has('subtitlerenderpgs'), false);
  assert.equal(s.getItem('tow-pgs-default-v1'), null);
});

test('标记写失败、写回原值 "false" 也超额（比 "true" 长）：删掉这个键，不留「开着却没标记」', () => {
  const s = memoryStorage({ subtitlerenderpgs: 'false' });
  const nearQuota = {
    map: s.map,
    getItem: s.getItem,
    removeItem: s.removeItem,
    setItem: (k, v) => {
      // 只允许覆盖成不更长的值；新增键（标记）超额
      const prev = s.map.get(k);
      if (prev === undefined || String(v).length > prev.length) throw new Error('QuotaExceededError');
      s.setItem(k, v);
    },
  };
  assert.equal(pgs.applyDefault(nearQuota), 'unavailable');
  assert.equal(s.map.has('subtitlerenderpgs'), false);
  assert.equal(s.getItem('tow-pgs-default-v1'), null);
});

test('标记写失败后恢复也出错：不抛出', () => {
  const s = memoryStorage({ subtitlerenderpgs: 'false' });
  const bad = {
    getItem: s.getItem,
    removeItem: () => { throw new Error('x'); },
    setItem: (k, v) => {
      if (k === 'tow-pgs-default-v1' || v === 'false') throw new Error('QuotaExceededError');
      s.setItem(k, v);
    },
  };
  assert.equal(pgs.applyDefault(bad), 'unavailable');
  assert.equal(pgs.applyDefault(markerQuotaStorage()), 'unavailable');
});

test('start：写 window.localStorage；访问 localStorage 本身抛错、没有 window 都不抛', () => {
  const s = memoryStorage();
  pgs.start({ localStorage: s, console: { debug() {} } });
  assert.equal(s.getItem('subtitlerenderpgs'), 'true');

  const win = {};
  Object.defineProperty(win, 'localStorage', { get() { throw new Error('SecurityError'); } });
  assert.doesNotThrow(() => pgs.start(win));
  assert.doesNotThrow(() => pgs.start(null));
  assert.doesNotThrow(() => pgs.start({ localStorage: s, console: { debug() { throw new Error('x'); } } }));
});

test('在浏览器里（没有 module）加载时自动执行，出错不影响页面', () => {
  const fs = require('node:fs');
  const vm = require('node:vm');
  const path = require('node:path');
  const code = fs.readFileSync(path.join(__dirname, '../Jellyfin.Plugin.TranscodeOffload/Web/pgsdefault.js'), 'utf8');

  const s = memoryStorage();
  const ctx = { window: { localStorage: s } };
  vm.runInNewContext(code, ctx);
  assert.equal(s.getItem('subtitlerenderpgs'), 'true');

  const bad = { window: {} };
  Object.defineProperty(bad.window, 'localStorage', { get() { throw new Error('SecurityError'); } });
  assert.doesNotThrow(() => vm.runInNewContext(code, bad));
});
