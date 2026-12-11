/*
 * Transcode Offload 插件 · 网页端默认打开「实验性 PGS 和 VobSub 字幕渲染」（M-815）
 *
 * jellyfin-web 12.4 把这个开关存在浏览器自己的 localStorage 里（appSettings，键名 subtitlerenderpgs，不带用户 Id，
 * 不同步到服务端）；播放前生成设备能力表时读它，值为 "true" 才声明浏览器能自己画 PGS（browserDeviceProfile.js:1613-1643）。
 * 没打开时，网页放带 PGS 字幕的片子一开字幕就要求服务端烧字幕。
 *
 * 本脚本由 File Transformation 注入 index.html（插件开关 DefaultRenderPgsWebScript 关着时不注入，脚本接口也只回空脚本），
 * 位置在 <head> 的最前面、带 defer：在 jellyfin-web 自己的脚本之前执行，所以一定赶在第一次播放之前。
 * 只做一件事：这个浏览器第一次遇到时（没有标记 tow-pgs-default-v1），把 subtitlerenderpgs 写成 "true"，再写标记；
 * 有标记就什么都不做——用户以后自己在「设置 → 字幕」里关掉，不会被改回去。
 * 设置写成功、标记没写成（比如配额将满：把 "false" 改成更短的 "true" 能成，再加标记超额）时，把设置恢复成原值
 * （原来没有这个键就删掉），不留下「已改成开、却没有标记」的状态——否则用户关掉后刷新又会被改回。
 * 全程 try/catch：localStorage 不可用（隐私模式、配额满）时什么也不做，下次打开页面再试，不影响页面。
 *
 * 纯函数 applyDefault 在 Node 里有单测（plugin/web-tests/pgsdefault.test.js），在 Node 里加载时只导出、不启动。
 */
(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module === 'object' && module && module.exports) {
        module.exports = api;
    } else {
        try {
            api.start(root);
        } catch (e) {
            // 什么都不做
        }
    }
})(typeof window !== 'undefined' ? window : this, function () {
    'use strict';

    /** jellyfin-web appSettings 里的键（不带用户 Id，同一浏览器所有账号共用）。 */
    var SETTING_KEY = 'subtitlerenderpgs';

    /** 本插件写过默认值的标记；以后要再推一次默认值就换成 v2。 */
    var MARKER_KEY = 'tow-pgs-default-v1';

    /**
     * 只在没有标记时写一次默认值。返回：
     * 'set'（写了）、'already'（有标记，不动）、'unavailable'（没有 localStorage 或读写出错，没写标记，下次再试）。
     * 先写设置、成功后再写标记：设置没写成就不留标记；标记没写成就把设置恢复成原值（原来没有就删掉）。
     */
    function applyDefault(storage) {
        try {
            if (!storage || typeof storage.getItem !== 'function' || typeof storage.setItem !== 'function' ||
                typeof storage.removeItem !== 'function') {
                return 'unavailable';
            }
            if (storage.getItem(MARKER_KEY) !== null) {
                return 'already';
            }
            var original = storage.getItem(SETTING_KEY);
            storage.setItem(SETTING_KEY, 'true');
            try {
                storage.setItem(MARKER_KEY, '1');
            } catch (e) {
                restoreSetting(storage, original);
                return 'unavailable';
            }
            return 'set';
        } catch (e) {
            return 'unavailable';
        }
    }

    /**
     * 标记写失败时把设置恢复成写之前的样子：原来没有这个键就删掉，否则写回原值。
     * 写回原值也可能超额（"false" 比 "true" 长一个字符），那就删掉这个键：jellyfin-web 只认 === 'true'，
     * 没有这个键和 "false" 一样是关，不会留下「已改成开、却没有标记」。恢复本身出错也不抛。
     */
    function restoreSetting(storage, original) {
        try {
            if (original === null) {
                storage.removeItem(SETTING_KEY);
            } else {
                storage.setItem(SETTING_KEY, original);
            }
        } catch (e) {
            try {
                storage.removeItem(SETTING_KEY);
            } catch (e2) {
                // 恢复不了也不影响页面
            }
        }
    }

    function start(win) {
        if (!win) {
            return;
        }
        var storage = null;
        try {
            // 访问 window.localStorage 本身在部分浏览器（禁用存储时）会抛错
            storage = win.localStorage;
        } catch (e) {
            storage = null;
        }
        var r = applyDefault(storage);
        try {
            if (r === 'set' && win.console && win.console.debug) {
                win.console.debug('[TranscodeOffload pgsdefault] ' + SETTING_KEY + ' set to true (first visit)');
            }
        } catch (e) {
            // 忽略
        }
    }

    return {
        SETTING_KEY: SETTING_KEY,
        MARKER_KEY: MARKER_KEY,
        applyDefault: applyDefault,
        start: start
    };
});
