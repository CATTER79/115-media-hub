/**
 * 自定义搜索站点管理弹窗模块（支持聚影类 JSON API 与 SeedHub 类 HTML 列表/详情站）。
 */
(function () {
    let customSitesCache = [];
    let customSitePresets = [];
    let customSiteEditingIndex = -1;

    function byId(id) {
        return document.getElementById(id);
    }

    function esc(text) {
        if (typeof escapeHtml === 'function') return escapeHtml(text);
        return String(text ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function notify(msg, tone = 'info') {
        if (typeof showToast === 'function') {
            showToast(msg, { tone, placement: 'top-center' });
        }
    }

    function renderCustomSitesList() {
        const listEl = byId('custom-sites-list');
        if (!listEl) return;
        if (!customSitesCache.length) {
            listEl.innerHTML = '<div class="rounded-xl border border-dashed border-slate-700 p-5 text-center text-xs text-slate-400">尚未添加自定义站点。点击上方「+ 新增网盘站」或「+ 新增磁力站」套用模板快速配置。</div>';
            return;
        }
        listEl.innerHTML = customSitesCache.map((site, idx) => {
            const typeBadge = site.adapter_type === 'json_api' ? 'JSON API' : 'HTML 列表/详情';
            const statusText = site.enabled !== false ? '已启用' : '已停用';
            const statusClass = site.enabled !== false
                ? 'text-emerald-300 border-emerald-500/30 bg-emerald-500/10'
                : 'text-slate-400 border-slate-700 bg-slate-800';
            const secretHint = [
                site.cookie_configured ? 'Cookie ✓' : '',
                site.auth_header_configured ? 'Auth ✓' : '',
            ].filter(Boolean).join(' · ');
            return `
                <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-950/60 px-3.5 py-2.5">
                    <div class="min-w-0 flex-1">
                        <div class="flex flex-wrap items-center gap-2">
                            <span class="text-sm font-semibold text-slate-100">${esc(site.name || site.id)}</span>
                            <span class="rounded-md border px-1.5 py-0.5 text-[11px] ${statusClass}">${statusText}</span>
                            <span class="rounded-md border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 text-[11px] text-sky-300">${typeBadge}</span>
                            <span class="text-[11px] text-slate-400">优先级 ${Number(site.priority || 100)}</span>
                            ${secretHint ? `<span class="text-[11px] text-amber-300">${esc(secretHint)}</span>` : ''}
                        </div>
                        <div class="mt-1 truncate text-xs text-slate-400">${esc((site.base_url || '') + (site.search_path || ''))}</div>
                    </div>
                    <div class="flex items-center gap-1.5">
                        <button type="button" onclick="toggleCustomSiteEnabled(${idx})" class="rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-2.5 py-1 text-xs text-slate-200">${site.enabled !== false ? '停用' : '启用'}</button>
                        <button type="button" onclick="editCustomSite(${idx})" class="rounded-lg border border-sky-600/50 bg-sky-600/20 hover:bg-sky-600/30 px-2.5 py-1 text-xs text-sky-200">编辑</button>
                        <button type="button" onclick="deleteCustomSite(${idx})" class="rounded-lg border border-rose-600/40 bg-rose-600/15 hover:bg-rose-600/25 px-2.5 py-1 text-xs text-rose-200">删除</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    function toggleCustomSiteRuleFields() {
        const adapter = String(byId('cs-adapter-type')?.value || 'json_api');
        byId('cs-rules-json')?.classList.toggle('hidden', adapter !== 'json_api');
        byId('cs-rules-html')?.classList.toggle('hidden', adapter !== 'html_list_detail');
    }

    function fillCustomSiteEditor(site, titleText) {
        const editor = byId('custom-site-editor');
        if (!editor) return;
        editor.classList.remove('hidden');
        const titleEl = byId('custom-site-editor-title');
        if (titleEl) titleEl.textContent = titleText;
        const setVal = (id, val) => { const el = byId(id); if (el) el.value = val ?? ''; };
        const setChk = (id, val) => { const el = byId(id); if (el) el.checked = !!val; };
        const rules = site.rules || {};

        setVal('cs-id', site.id || '');
        setVal('cs-name', site.name || '');
        setVal('cs-adapter-type', site.adapter_type || 'html_list_detail');
        setVal('cs-priority', site.priority ?? 100);
        setVal('cs-base-url', site.base_url || '');
        setVal('cs-search-path', site.search_path || '');
        setVal('cs-method', site.method || 'GET');
        setVal('cs-timeout', site.timeout_seconds ?? 12);
        setVal('cs-rate-limit', site.rate_limit_ms ?? 800);
        setVal('cs-max-results', site.max_results ?? 30);
        setVal('cs-max-detail', site.max_detail_fetch ?? 8);
        setVal('cs-link-types', Array.isArray(site.link_types) ? site.link_types.join(', ') : '');
        setVal('cs-post-body', site.post_body_template || '');
        setVal('cs-cookie', '');
        setVal('cs-auth-header', '');
        setChk('cs-enabled', site.enabled !== false);
        setChk('cs-use-proxy', !!site.use_proxy);

        const cookieLabel = byId('cs-cookie-label');
        if (cookieLabel) {
            cookieLabel.textContent = site.cookie_configured
                ? '站点 Cookie（已保存，留空不变）'
                : '站点 Cookie（可选，敏感凭据）';
        }
        const authLabel = byId('cs-auth-label');
        if (authLabel) {
            authLabel.textContent = site.auth_header_configured
                ? 'Authorization 头（已保存，留空不变）'
                : 'Authorization 头（可选，敏感凭据）';
        }

        setVal('cs-r-items-path', rules.items_path || '');
        setVal('cs-r-title-field', rules.title_field || 'title');
        setVal('cs-r-link-field', rules.link_field || 'url');
        setVal('cs-r-code-field', rules.code_field || '');
        setVal('cs-r-size-field', rules.size_field || '');
        setVal('cs-r-date-field', rules.date_field || '');

        setVal('cs-r-list-selector', rules.list_selector || '');
        setVal('cs-r-item-title-selector', rules.item_title_selector || '');
        setVal('cs-r-item-href-selector', rules.item_href_selector || '');
        setVal('cs-r-detail-link-selector', rules.detail_link_selector || '');
        setVal('cs-r-link-regex', rules.link_regex || '');
        setVal('cs-r-code-regex', rules.code_regex || '');

        const resultEl = byId('cs-test-result');
        if (resultEl) {
            resultEl.classList.add('hidden');
            resultEl.innerHTML = '';
        }
        toggleCustomSiteRuleFields();
    }

    function readCustomSiteEditorPayload() {
        const val = (id) => String(byId(id)?.value || '').trim();
        const num = (id, fb) => { const n = Number(byId(id)?.value); return Number.isFinite(n) ? n : fb; };
        const adapter = val('cs-adapter-type') || 'html_list_detail';
        const linkTypes = val('cs-link-types').split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
        const rules = adapter === 'json_api'
            ? {
                items_path: val('cs-r-items-path'),
                title_field: val('cs-r-title-field') || 'title',
                link_field: val('cs-r-link-field') || 'url',
                code_field: val('cs-r-code-field'),
                size_field: val('cs-r-size-field'),
                date_field: val('cs-r-date-field'),
            }
            : {
                list_selector: val('cs-r-list-selector'),
                item_title_selector: val('cs-r-item-title-selector'),
                item_href_selector: val('cs-r-item-href-selector'),
                detail_link_selector: val('cs-r-detail-link-selector'),
                link_regex: val('cs-r-link-regex'),
                code_regex: val('cs-r-code-regex'),
            };
        return {
            id: val('cs-id'),
            name: val('cs-name'),
            enabled: !!byId('cs-enabled')?.checked,
            adapter_type: adapter,
            base_url: val('cs-base-url'),
            search_path: val('cs-search-path'),
            method: val('cs-method') || 'GET',
            post_body_template: val('cs-post-body'),
            use_proxy: !!byId('cs-use-proxy')?.checked,
            timeout_seconds: num('cs-timeout', 12),
            rate_limit_ms: num('cs-rate-limit', 800),
            priority: num('cs-priority', 100),
            max_results: num('cs-max-results', 30),
            max_detail_fetch: num('cs-max-detail', 8),
            link_types: linkTypes,
            cookie: val('cs-cookie'),
            auth_header: val('cs-auth-header'),
            rules,
        };
    }

    async function persistCustomSites(nextSites) {
        const res = await fetch('/resource/custom_sites/save', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sites: nextSites }),
        });
        const data = await res.json();
        if (!res.ok || !data?.ok) {
            throw new Error(data?.error || '保存自定义站点失败');
        }
        customSitesCache = Array.isArray(data.sites) ? data.sites : [];
        renderCustomSitesList();
        if (typeof refreshResourceState === 'function') {
            void refreshResourceState({ allowSearch: false });
        }
        return customSitesCache;
    }

    window.openCustomSitesModal = async function () {
        const modal = byId('custom-sites-modal');
        if (!modal) return;
        modal.classList.remove('hidden');
        byId('custom-site-editor')?.classList.add('hidden');
        customSiteEditingIndex = -1;
        try {
            const res = await fetch('/resource/custom_sites');
            const data = await res.json();
            customSitesCache = Array.isArray(data?.sites) ? data.sites : [];
            customSitePresets = Array.isArray(data?.presets) ? data.presets : [];
            renderCustomSitesList();
        } catch (err) {
            notify(`读取站点失败：${err.message || err}`, 'error');
        }
    };

    window.closeCustomSitesModal = function () {
        byId('custom-sites-modal')?.classList.add('hidden');
    };

    window.startAddCustomSite = function (presetKey = '') {
        customSiteEditingIndex = -1;
        const preset = customSitePresets.find(p => p.key === presetKey) || { adapter_type: 'html_list_detail', rules: {} };
        fillCustomSiteEditor({ ...preset, id: '', enabled: true }, '新增自定义站点');
    };

    window.editCustomSite = function (idx) {
        if (idx < 0 || idx >= customSitesCache.length) return;
        customSiteEditingIndex = idx;
        fillCustomSiteEditor(customSitesCache[idx], `编辑站点：${customSitesCache[idx].name || customSitesCache[idx].id}`);
    };

    window.cancelEditCustomSite = function () {
        customSiteEditingIndex = -1;
        byId('custom-site-editor')?.classList.add('hidden');
    };

    window.toggleCustomSiteRuleFields = toggleCustomSiteRuleFields;

    window.saveEditingCustomSite = async function () {
        const payload = readCustomSiteEditorPayload();
        const nextSites = customSitesCache.slice();
        if (customSiteEditingIndex >= 0 && customSiteEditingIndex < nextSites.length) {
            nextSites[customSiteEditingIndex] = payload;
        } else {
            nextSites.push(payload);
        }
        try {
            await persistCustomSites(nextSites);
            window.cancelEditCustomSite();
            notify('自定义站点已保存', 'success');
        } catch (err) {
            notify(err.message || '保存失败', 'error');
        }
    };

    window.toggleCustomSiteEnabled = async function (idx) {
        if (idx < 0 || idx >= customSitesCache.length) return;
        const nextSites = customSitesCache.map((s, i) => (i === idx ? { ...s, enabled: s.enabled === false } : s));
        try {
            await persistCustomSites(nextSites);
            notify('站点状态已更新', 'success');
        } catch (err) {
            notify(err.message || '操作失败', 'error');
        }
    };

    window.deleteCustomSite = async function (idx) {
        if (idx < 0 || idx >= customSitesCache.length) return;
        const nextSites = customSitesCache.filter((_, i) => i !== idx);
        try {
            await persistCustomSites(nextSites);
            if (customSiteEditingIndex === idx) window.cancelEditCustomSite();
            notify('站点已删除', 'success');
        } catch (err) {
            notify(err.message || '删除失败', 'error');
        }
    };

    window.testEditingCustomSite = async function () {
        const resultEl = byId('cs-test-result');
        if (!resultEl) return;
        const payload = readCustomSiteEditorPayload();
        const keyword = String(byId('cs-test-keyword')?.value || '流浪地球').trim();
        resultEl.classList.remove('hidden');
        resultEl.innerHTML = '<div class="text-slate-400">正在请求站点并测试解析规则...</div>';
        try {
            const res = await fetch('/resource/custom_sites/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ site: payload, keyword }),
            });
            const data = await res.json();
            if (data.challenge_detected) {
                const openLink = data.browser_url
                    ? `<a href="${esc(data.browser_url)}" target="_blank" rel="noopener noreferrer" class="underline text-sky-300 ml-2">在浏览器打开（配油猴脚本推送）</a>`
                    : '';
                resultEl.innerHTML = `<div class="text-amber-300">⚠️ ${esc(data.error || '站点需要浏览器人机校验')}${openLink}</div>`;
                return;
            }
            if (!data.ok) {
                resultEl.innerHTML = `<div class="text-rose-300">❌ 测试失败：${esc(data.error || '未知错误')}</div>`;
                return;
            }
            const items = Array.isArray(data.items) ? data.items : [];
            const preview = items.slice(0, 5).map(item => `
                <div class="rounded-lg border border-slate-800 bg-slate-950/70 px-2.5 py-1.5">
                    <div class="font-medium text-slate-100">${esc(item.title || '')}</div>
                    <div class="text-[11px] text-slate-400 mt-0.5">[${esc(item.link_type || '')}] ${esc((item.extra?.size_text || '') + ' ' + (item.link_url || '').slice(0, 90))}</div>
                </div>
            `).join('');
            resultEl.innerHTML = `
                <div class="text-emerald-300">✅ 解析成功：命中 ${Number(data.item_count || 0)} 条（耗时 ${Number(data.elapsed_ms || 0)}ms）</div>
                ${preview || '<div class="text-slate-400">未匹配到链接，请调整选择器或测试关键词。</div>'}
            `;
        } catch (err) {
            resultEl.innerHTML = `<div class="text-rose-300">❌ 请求失败：${esc(err.message || String(err))}</div>`;
        }
    };

    window.clearCustomSiteSearchCache = async function () {
        try {
            const res = await fetch('/resource/custom_sites/clear-cache', { method: 'POST' });
            const data = await res.json();
            notify(`已清空站点缓存（${Number(data?.cleared || 0)} 条）`, 'success');
        } catch (err) {
            notify(`清空缓存失败：${err.message || err}`, 'error');
        }
    };
})();
