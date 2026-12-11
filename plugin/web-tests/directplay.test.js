// M-776 网页选版本脚本的纯函数单测：只在 GitHub Actions 里跑（node --test plugin/web-tests）
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const dp = require('../Jellyfin.Plugin.TranscodeOffload/Web/directplay.js');

const SRC = '/media/Movies/Foo (2020)/Foo (2020).mkv';
const OUT = '/media/Movies/Foo (2020)/Foo (2020) - 1080p HEVC SDR.mp4';
const OUT2 = '/media/Movies/Foo (2020)/Foo (2020) - 2160p HEVC HDR10.mp4';
const s = (Id, Path, SupportsDirectPlay) => ({ Id, Path, SupportsDirectPlay });

test('只有成品能直放 → 换成成品', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false), s('out', OUT, true)]), 'out');
});

test('都能直放 → 不动（默认版本能直放就不换）', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, true), s('out', OUT, true)]), null);
  assert.equal(dp.pickDirectPlaySource('out', [s('out', OUT, true), s('src', SRC, true)]), null);
});

test('默认是放不了的成品、原片和另一个成品都能直放 → 原片优先', () => {
  assert.equal(dp.pickDirectPlaySource('out2', [s('out2', OUT2, false), s('out', OUT, true), s('src', SRC, true)]), 'src');
});

test('都不能直放 → 不动', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false), s('out', OUT, false)]), null);
});

test('当前版本不在结果里 / 没有明确判定 / 空输入 → 不动', () => {
  assert.equal(dp.pickDirectPlaySource('x', [s('src', SRC, false), s('out', OUT, true)]), null);
  assert.equal(dp.pickDirectPlaySource('src', [{ Id: 'src', Path: SRC }, s('out', OUT, true)]), null);
  assert.equal(dp.pickDirectPlaySource('src', null), null);
  assert.equal(dp.pickDirectPlaySource(null, [s('out', OUT, true)]), null);
  assert.equal(dp.pickDirectPlaySource('src', [null, s('src', SRC, false), s('out', OUT, true)]), 'out');
});

test('成品按命名规则识别（和插件 TargetPlanner 一致）', () => {
  assert.equal(dp.isOutputPath(OUT), true);
  assert.equal(dp.isOutputPath(OUT2), true);
  assert.equal(dp.isOutputPath('C:\\Movies\\Foo (2020)\\Foo (2020) - 720p HEVC SDR.mp4'), true);
  assert.equal(dp.isOutputPath(SRC), false);
  assert.equal(dp.isOutputPath('/m/Foo (2020)/Foo (2020) - 2160p REMUX.mkv'), false);
  assert.equal(dp.isOutputPath(''), false);
  assert.equal(dp.isOutputPath(undefined), false);
});

test('详情页 hash 里取条目 id', () => {
  assert.equal(dp.itemIdFromHash('#/details?id=4f044ee7060d7772aa335cf8c8379d49&serverId=abc'), '4f044ee7060d7772aa335cf8c8379d49');
  assert.equal(dp.itemIdFromHash('#!/details?serverId=abc&id=4f044ee7-060d-7772-aa33-5cf8c8379d49'), '4f044ee7-060d-7772-aa33-5cf8c8379d49');
  assert.equal(dp.itemIdFromHash('#/home'), null);
  assert.equal(dp.itemIdFromHash('#/details?id=<script>'), null);
  assert.equal(dp.itemIdFromHash(''), null);
});

const probe = (supported, hdr10) => ({
  video: (m) => supported.some((x) => m.includes(x)),
  audio: (m) => supported.some((x) => m.includes(x)),
  mse: () => false,
  hdr10,
});
const ranges = (p, codec) => p.CodecProfiles.find((c) => c.Codec === codec).Conditions.find((c) => c.Property === 'VideoRangeType').Value;

test('DeviceProfile：只报浏览器说能解的编码', () => {
  const p = dp.buildDeviceProfile(probe(['avc1', 'mp4a.40.2'], false));
  assert.deepEqual(p.DirectPlayProfiles, [{ Container: 'mp4,m4v,mov', Type: 'Video', VideoCodec: 'h264', AudioCodec: 'aac' }]);
  assert.equal(ranges(p, 'hevc'), 'SDR');
});

test('DeviceProfile：HEVC Main10 + HDR10 才报 HDR10，从不报杜比视界', () => {
  const full = dp.buildDeviceProfile(probe(['avc1', 'hvc1.1', 'hvc1.2.4', 'mp4a.40.2', 'ec-3'], true));
  assert.equal(full.DirectPlayProfiles[0].VideoCodec, 'h264,hevc');
  assert.equal(full.DirectPlayProfiles[0].AudioCodec, 'aac,eac3');
  assert.equal(ranges(full, 'hevc'), 'SDR|HDR10|HDR10Plus');
  assert.ok(!JSON.stringify(full).includes('DOVI'));

  const noHdr = dp.buildDeviceProfile(probe(['avc1', 'hvc1.1', 'hvc1.2.4', 'mp4a.40.2'], false));
  assert.equal(ranges(noHdr, 'hevc'), 'SDR');

  const main8 = dp.buildDeviceProfile(probe(['avc1', 'hvc1.1', 'mp4a.40.2'], true));
  assert.equal(ranges(main8, 'hevc'), 'SDR');
  assert.ok(main8.CodecProfiles.find((c) => c.Codec === 'hevc').Conditions.some((c) => c.Property === 'VideoBitDepth'));
});

test('DeviceProfile：什么都不支持 → 没有直放档案', () => {
  assert.deepEqual(dp.buildDeviceProfile(probe([], false)).DirectPlayProfiles, []);
  assert.deepEqual(dp.buildDeviceProfile(null).DirectPlayProfiles, []);
});

test('在 Node 里加载只导出、不启动；start 没有浏览器环境时直接返回', () => {
  assert.equal(typeof dp.start, 'function');
  assert.doesNotThrow(() => dp.start(undefined));
  assert.doesNotThrow(() => dp.start({}));
});
