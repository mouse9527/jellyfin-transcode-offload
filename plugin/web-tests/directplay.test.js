// M-776 网页选版本脚本的纯函数单测：只在 GitHub Actions 里跑（node --test plugin/web-tests/directplay.test.js）
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const dp = require('../Jellyfin.Plugin.TranscodeOffload/Web/directplay.js');

const SRC = '/media/Movies/Foo (2020)/Foo (2020).mkv';
const OUT = '/media/Movies/Foo (2020)/Foo (2020) - 1080p HEVC SDR.mp4';
const OUT2 = '/media/Movies/Foo (2020)/Foo (2020) - 2160p HEVC HDR10.mp4';

// 浏览器能力替身：supported 里的子串出现在探测串里就算支持
const probe = (supported, hdr10 = false, mseSupported = []) => ({
  video: (m) => supported.some((x) => m.includes(x)),
  audio: (m) => supported.some((x) => m.includes(x)),
  // MSE 替身：探测不应该用它（审查 R3）
  mse: (m) => mseSupported.some((x) => m.includes(x)),
  hdr10,
});

// 典型桌面 Chrome：H.264 到 5.2，HEVC Main/Main10 到 5.1，HDR10
const CHROME = dp.probeLimits(probe(['avc1', 'hvc1.1.L120', 'hvc1.1.4.L123', 'hvc1.2.4.L123', 'hvc1.2.4.L153', 'mp4a.40.2', 'ec-3'], true));
// 只到 HEVC level 4.1 的浏览器（审查 R2 的场景）
const HEVC41 = dp.probeLimits(probe(['avc1', 'hvc1.1.L120', 'hvc1.1.4.L123', 'hvc1.2.4.L123', 'mp4a.40.2'], true));
// 只有 H.264
const H264ONLY = dp.probeLimits(probe(['avc1', 'mp4a.40.2']));

const vs = (Codec, Profile, Level, VideoRangeType, BitDepth, extra = {}) => ({ Type: 'Video', Codec, Profile, Level, VideoRangeType, BitDepth, ...extra });
const HEVC_SDR_1080 = vs('hevc', 'Main', 123, 'SDR', 8);
const HEVC_HDR10_2160 = vs('hevc', 'Main 10', 153, 'HDR10', 10);
const DV7 = vs('hevc', 'Main 10', 153, 'DOVIWithEL', 10);
const H264_HIGH_41 = vs('h264', 'High', 41, 'SDR', 8);
const s = (Id, Path, SupportsDirectPlay, video) => ({ Id, Path, SupportsDirectPlay, MediaStreams: video ? [{ Type: 'Audio', Codec: 'aac' }, video] : [] });

test('只有成品能直放（浏览器也核得过）→ 换成成品', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT2, true, HEVC_HDR10_2160)], CHROME), 'out');
});

test('都能直放 → 不动（默认版本能直放就不换）', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, true, H264_HIGH_41), s('out', OUT, true, HEVC_SDR_1080)], CHROME), null);
  assert.equal(dp.pickDirectPlaySource('out', [s('out', OUT, true, HEVC_SDR_1080), s('src', SRC, true, H264_HIGH_41)], CHROME), null);
});

test('默认是放不了的成品、原片和另一个成品都能直放 → 原片优先', () => {
  assert.equal(
    dp.pickDirectPlaySource('out2', [s('out2', OUT2, false, HEVC_HDR10_2160), s('out', OUT, true, HEVC_SDR_1080), s('src', SRC, true, H264_HIGH_41)], CHROME),
    'src');
});

test('都不能直放 → 不动', () => {
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, false, HEVC_SDR_1080)], CHROME), null);
});

test('审查 R2：成品 level 5.1 超出浏览器 HEVC 上限 4.1 → 不换（即使服务端说能直放）', () => {
  assert.equal(HEVC41.video.hevc.maxLevel, 123);
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT2, true, HEVC_HDR10_2160)], HEVC41), null);
  // 同一浏览器上 level 4.1 的成品可以换
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, HEVC_SDR_1080)], HEVC41), 'out');
});

test('确认不了的候选一律不换：缺 level / profile / 动态范围、没有视频流、浏览器不支持的编码 / profile / 动态范围', () => {
  const pick = (video, lim = CHROME) => dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, video)], lim);
  assert.equal(pick(vs('hevc', 'Main', undefined, 'SDR', 8)), null);
  assert.equal(pick(vs('hevc', 'Main', 0, 'SDR', 8)), null);
  assert.equal(pick(vs('hevc', '', 123, 'SDR', 8)), null);
  assert.equal(pick(vs('hevc', 'Main', 123, undefined, 8)), null);
  assert.equal(pick(vs('hevc', 'Main', 123, 'SDR', undefined)), null);
  assert.equal(pick(null), null);
  assert.equal(pick(HEVC_SDR_1080, H264ONLY), null);
  assert.equal(pick(vs('hevc', 'Rext', 123, 'SDR', 8)), null);
  assert.equal(pick(vs('h264', 'High 10', 41, 'SDR', 10)), null);
  assert.equal(pick(vs('h264', 'High', 41, 'SDR', 10)), null);
  assert.equal(pick(vs('h264', 'High', 51, 'HDR10', 8)), null);
  assert.equal(pick(vs('hevc', 'Main 10', 153, 'HLG', 10)), null);
  assert.equal(pick(vs('hevc', 'Main', 123, 'SDR', 8, { IsInterlaced: true })), null);
  assert.equal(pick(vs('hevc', 'Main', 123, 'SDR', 8, { IsAnamorphic: true })), null);
  // 没有 limits：一律不换
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, HEVC_SDR_1080)]), null);
});

test('审查 R3：MSE 说能解 HEVC 5.1、canPlayType 只到 4.1 → 上限按 canPlayType 的 4.1，5.1 成品不换', () => {
  const lim = dp.probeLimits(probe(
    ['avc1', 'hvc1.1.L120', 'hvc1.1.4.L123', 'hvc1.2.4.L123', 'mp4a.40.2'], true,
    ['hvc1.2.4.L153', 'hvc1.2.4.L183', 'av01']));
  assert.equal(lim.video.hevc.maxLevel, 123);
  assert.equal(lim.video.av1, undefined);
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT2, true, HEVC_HDR10_2160)], lim), null);
  assert.equal(dp.buildDeviceProfile(lim).CodecProfiles.find((c) => c.Codec === 'hevc').Conditions.find((c) => c.Property === 'VideoLevel').Value, '123');
});

test('审查 R3：AV1 只有 8 bit 通过 → 不报 AV1，AV1 候选不换；8 / 10 bit 都通过才报', () => {
  const only8 = dp.probeLimits(probe(['avc1', 'av01.0.15M.08', 'mp4a.40.2'], true));
  assert.equal(only8.video.av1, undefined);
  assert.ok(!dp.buildDeviceProfile(only8).DirectPlayProfiles[0].VideoCodec.includes('av1'));
  const AV1_8 = vs('av1', 'Main', 8, 'SDR', 8);
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, AV1_8)], only8), null);

  const both = dp.probeLimits(probe(['avc1', 'av01.0.15M.08', 'av01.0.15M.10', 'mp4a.40.2'], true));
  assert.deepEqual(both.video.av1, { profiles: ['main'], maxLevel: 15, ranges: ['SDR', 'HDR10', 'HDR10Plus'], maxBitDepth: 10 });
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, AV1_8)], both), 'out');
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, vs('av1', 'Main', 8, 'SDR', 12))], both), null);
});

test('位深复核：HEVC 只支持 Main（8 bit）时 10 bit 候选不换', () => {
  const main8 = dp.probeLimits(probe(['avc1', 'hvc1.1.L120', 'hvc1.1.4.L123']));
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, vs('hevc', 'Main', 123, 'SDR', 10))], main8), null);
  assert.equal(dp.pickDirectPlaySource('src', [s('src', SRC, false, DV7), s('out', OUT, true, HEVC_SDR_1080)], main8), 'out');
});

test('当前版本不在结果里 / 没有明确判定 / 空输入 → 不动', () => {
  assert.equal(dp.pickDirectPlaySource('x', [s('src', SRC, false, DV7), s('out', OUT, true, HEVC_SDR_1080)], CHROME), null);
  assert.equal(dp.pickDirectPlaySource('src', [{ Id: 'src', Path: SRC }, s('out', OUT, true, HEVC_SDR_1080)], CHROME), null);
  assert.equal(dp.pickDirectPlaySource('src', null, CHROME), null);
  assert.equal(dp.pickDirectPlaySource(null, [s('out', OUT, true, HEVC_SDR_1080)], CHROME), null);
  assert.equal(dp.pickDirectPlaySource('src', [null, s('src', SRC, false, DV7), s('out', OUT, true, HEVC_SDR_1080)], CHROME), 'out');
});

test('probeLimits 照 jellyfin-web 12.4 的探测：level / profile / 动态范围', () => {
  assert.deepEqual(CHROME.video.h264, { profiles: ['high', 'main', 'baseline', 'constrained baseline'], maxLevel: 52, ranges: ['SDR'], maxBitDepth: 8 });
  assert.deepEqual(CHROME.video.hevc, { profiles: ['main', 'main 10'], maxLevel: 153, ranges: ['SDR', 'HDR10', 'HDR10Plus'], maxBitDepth: 10 });

  const h264Base = dp.probeLimits(probe(['avc1.42E01E, mp4a.40.2']));
  assert.equal(h264Base.video.h264.maxLevel, 42);
  assert.equal(h264Base.video.hevc, undefined);

  // HEVC 只有 Main（8 bit）：不报 Main 10，也不报 HDR10
  const main8 = dp.probeLimits(probe(['avc1', 'hvc1.1.L120', 'hvc1.1.4.L123'], true));
  assert.deepEqual(main8.video.hevc, { profiles: ['main'], maxLevel: 123, ranges: ['SDR'], maxBitDepth: 8 });

  // 只有 MSE 说能解：一律不算（Web 播放档案只看 canPlayType）
  assert.deepEqual(dp.probeLimits(probe([], true, ['avc1', 'hvc1', 'av01', 'vp9'])).video, {});

  // 能解 Main10 但不支持 HDR10：只报 SDR
  const noHdr = dp.probeLimits(probe(['avc1', 'hvc1.1.L120', 'hvc1.2.4.L153'], false));
  assert.deepEqual(noHdr.video.hevc.ranges, ['SDR']);

  assert.deepEqual(dp.probeLimits(probe([])).video, {});
  assert.deepEqual(dp.probeLimits(null).video, {});
});

test('DeviceProfile 带上 level / profile / 动态范围 / 隔行条件，从不报杜比视界', () => {
  const p = dp.buildDeviceProfile(CHROME);
  assert.deepEqual(p.DirectPlayProfiles, [{ Container: 'mp4,m4v,mov', Type: 'Video', VideoCodec: 'h264,hevc', AudioCodec: 'aac,eac3' }]);
  const hevc = p.CodecProfiles.find((c) => c.Codec === 'hevc').Conditions;
  const cond = (prop) => hevc.find((c) => c.Property === prop);
  assert.deepEqual(cond('VideoLevel'), { Condition: 'LessThanEqual', Property: 'VideoLevel', Value: '153', IsRequired: false });
  assert.equal(cond('VideoProfile').Value, 'main|main 10');
  assert.equal(cond('VideoRangeType').Value, 'SDR|HDR10|HDR10Plus');
  assert.equal(cond('IsInterlaced').Value, 'true');
  // 和 Web 桌面档案一致，不加非方形像素条件（只在浏览器侧复核候选时更严）
  assert.equal(cond('IsAnamorphic'), undefined);
  assert.ok(!JSON.stringify(p).includes('DOVI'));

  const p41 = dp.buildDeviceProfile(HEVC41);
  assert.equal(p41.CodecProfiles.find((c) => c.Codec === 'hevc').Conditions.find((c) => c.Property === 'VideoLevel').Value, '123');

  assert.deepEqual(dp.buildDeviceProfile(dp.probeLimits(probe([]))).DirectPlayProfiles, []);
  assert.deepEqual(dp.buildDeviceProfile(null).DirectPlayProfiles, []);
});

test('开关状态：只有明确为 true 才算开', () => {
  assert.equal(dp.switchOn({ Enabled: true }), true);
  assert.equal(dp.switchOn({ enabled: true }), true);
  assert.equal(dp.switchOn({ Enabled: false }), false);
  assert.equal(dp.switchOn({ Enabled: 'true' }), false);
  assert.equal(dp.switchOn(null), false);
  assert.equal(dp.switchOn(undefined), false);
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

test('在 Node 里加载只导出、不启动；start 没有浏览器环境时直接返回', () => {
  assert.equal(typeof dp.start, 'function');
  assert.doesNotThrow(() => dp.start(undefined));
  assert.doesNotThrow(() => dp.start({}));
});
