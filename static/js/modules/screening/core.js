/**
 * Phase 4: 检片台（Screening Desk）前端交互、键盘流（J/K/Enter/X/E）与检查点核验控制。
 */
(function () {
    let screeningItems = [];
    let screeningSelectedIndex = -1;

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

    function updatePendingBadge(count) {
        const num = Number(count || 0);
        const badge = byId('screening-pending-badge');
        if (!badge) return;
        badge.textContent = num > 99 ? '99+' : String(num);
        badge.classList.toggle('hidden', num <= 0);
    }

    function renderScreeningList() {
        const listEl = byId('screening-queue-list');
        if (!listEl) return;
        if (!screeningItems.length) {
            listEl.innerHTML = '<div class="rounded-xl border border-dashed border-slate-700 p-8 text-center text-xs text-slate-400">当前筛选下没有条目。</div>';
            renderScreeningDetail();
            return;
        }
        if (screeningSelectedIndex < 0 || screeningSelectedIndex >= screeningItems.length) {
            screeningSelectedIndex = 0;
        }
        listEl.innerHTML = screeningItems.map((item, idx) => {
            const active = idx === screeningSelectedIndex;
            const ring = active ? 'border-sky-500 bg-sky-500/10' : 'border-slate-800 bg-slate-950/60 hover:border-slate-700';
            const conf = Number(item.ai_confidence || 0);
            const confClass = conf >= 80 ? 'text-emerald-300' : (conf >= 50 ? 'text-amber-300' : 'text-rose-300');
            const stageTag = item.checkpoint_stage && item.checkpoint_stage !== 'queued'
                ? `<span class="rounded bg-indigo-500/20 border border-indigo-500/40 px-1.5 py-0.5 text-[10px] text-indigo-200">${esc(item.checkpoint_stage)}</span>`
                : '';
            return `
                <button type="button" onclick="selectScreeningIndex(${idx})" class="w-full text-left rounded-xl border p-3 transition ${ring}">
                    <div class="flex items-center justify-between gap-2">
                        <span class="font-semibold text-sm text-slate-100 truncate">${esc(item.title || '')}</span>
                        <span class="text-xs font-mono ${confClass}">${conf}%</span>
                    </div>
                    <div class="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-400">
                        <span class="rounded bg-slate-800 px-1.5 py-0.5 text-slate-200">${esc(item.link_type || '')}</span>
                        <span>${esc(item.media_type === 'tv' ? `剧集 S${String(item.season || 1).padStart(2, '0')}` : '电影')}</span>
                        ${item.source_name ? `<span>· ${esc(item.source_name)}</span>` : ''}
                        ${stageTag}
                    </div>
                </button>
            `;
        }).join('');
        renderScreeningDetail();
    }

    function renderScreeningDetail() {
        const pane = byId('screening-detail-pane');
        if (!pane) return;
        const item = screeningItems[screeningSelectedIndex];
        if (!item) {
            pane.innerHTML = '<div class="text-center text-xs text-slate-400 py-10">从左侧选择一条待审条目查看 AI 判定理由、释放标签与检查点状态。</div>';
            return;
        }
        const meta = item.release_meta || {};
        const tags = [meta.resolution, meta.hdr, meta.subtitle, meta.size_text, meta.parser_engine].filter(Boolean);
        const epsText = Array.isArray(item.episodes) && item.episodes.length ? item.episodes.join(',') : '';
        pane.innerHTML = `
            <div class="flex flex-wrap items-start justify-between gap-3 border-b border-slate-800 pb-3">
                <div>
                    <div class="text-base font-bold text-slate-100">${esc(item.title)} ${item.year ? `(${item.year})` : ''}</div>
                    <div class="mt-1 flex flex-wrap items-center gap-1.5 text-xs">
                        <span class="rounded-md bg-sky-500/20 border border-sky-500/40 px-2 py-0.5 text-sky-200">${esc(item.link_type)}</span>
                        <span class="rounded-md bg-slate-800 px-2 py-0.5 text-slate-200">置信度 ${Number(item.ai_confidence || 0)}%</span>
                        <span class="rounded-md bg-slate-800 px-2 py-0.5 text-slate-300">检查点：${esc(item.checkpoint_stage || 'queued')}</span>
                        ${tags.map(t => `<span class="rounded-md bg-emerald-500/15 border border-emerald-500/30 px-2 py-0.5 text-emerald-200">${esc(t)}</span>`).join('')}
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-1.5">
                    <button type="button" onclick="approveSelectedScreening()" class="rounded-xl bg-emerald-600 hover:bg-emerald-500 px-3.5 py-1.5 text-xs font-bold text-white">批准入库 (Enter)</button>
                    <button type="button" onclick="rejectSelectedScreening()" class="rounded-xl border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs text-slate-200">忽略 (X)</button>
                    <button type="button" onclick="ignoreWorkSelectedScreening()" class="rounded-xl border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/25 px-3 py-1.5 text-xs text-rose-200">不再接收</button>
                </div>
            </div>

            <div class="rounded-xl border border-slate-800 bg-slate-900/70 p-3 text-xs space-y-1">
                <div class="text-slate-400">AI / 规则判定理由：</div>
                <div class="text-slate-200 leading-5">${esc(item.ai_reason || '无')}</div>
                ${item.error_message ? `<div class="text-amber-300 mt-1">检查点状态说明：${esc(item.error_message)}</div>` : ''}
            </div>

            <div class="grid grid-cols-1 md:grid-cols-3 gap-2.5 text-xs">
                <label class="block">
                    <span class="text-slate-400">片名</span>
                    <input id="sd-edit-title" value="${esc(item.title)}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                </label>
                <label class="block">
                    <span class="text-slate-400">TMDB ID</span>
                    <input id="sd-edit-tmdb" type="number" value="${Number(item.tmdb_id || 0)}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                </label>
                <label class="block">
                    <span class="text-slate-400">类型</span>
                    <select id="sd-edit-type" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                        <option value="movie" ${item.media_type === 'movie' ? 'selected' : ''}>电影</option>
                        <option value="tv" ${item.media_type === 'tv' ? 'selected' : ''}>剧集</option>
                    </select>
                </label>
                <label class="block">
                    <span class="text-slate-400">年份</span>
                    <input id="sd-edit-year" type="number" value="${Number(item.year || 0)}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                </label>
                <label class="block">
                    <span class="text-slate-400">季号</span>
                    <input id="sd-edit-season" type="number" value="${Number(item.season || 0)}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                </label>
                <label class="block">
                    <span class="text-slate-400">集数（逗号分隔）</span>
                    <input id="sd-edit-episodes" value="${esc(epsText)}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100">
                </label>
            </div>

            <div class="flex flex-wrap items-end gap-2 text-xs">
                <label class="block flex-1 min-w-[200px]">
                    <span class="text-slate-400">115 保存目录（留空走默认/接收夹）</span>
                    <input id="sd-edit-savepath" value="${esc(item.target_savepath || '')}" class="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-slate-100" placeholder="例如：/接收 或 /影视/电视剧">
                </label>
                <button type="button" onclick="pickScreeningFolder()" class="rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-slate-200">选择目录</button>
                <button type="button" onclick="saveSelectedScreeningEdit()" class="rounded-lg bg-sky-600 hover:bg-sky-500 px-3 py-1.5 text-white font-semibold">保存修正</button>
                <button type="button" onclick="reparseSelectedScreening()" class="rounded-lg border border-amber-500/40 bg-amber-500/15 hover:bg-amber-500/25 px-3 py-1.5 text-amber-200">重新识别</button>
                <button type="button" onclick="reconcileSelectedScreening()" class="rounded-lg border border-indigo-500/40 bg-indigo-500/15 hover:bg-indigo-500/25 px-3 py-1.5 text-indigo-200">只读核验</button>
            </div>

            <div class="rounded-xl border border-slate-800 bg-slate-900/40 p-2.5 text-[11px] text-slate-400 break-all">
                <div>链接：${esc(item.link_url || '')}</div>
                ${item.raw_text ? `<div class="mt-1 line-clamp-3">原文：${esc(item.raw_text)}</div>` : ''}
            </div>
        `;
    }

    window.refreshScreeningPendingBadge = async function () {
        try {
            const res = await fetch('/screening/count');
            if (!res.ok) return;
            const data = await res.json();
            updatePendingBadge(data?.pending_count || 0);
        } catch (e) {}
    };

    window.refreshScreeningQueue = async function () {
        const decision = String(byId('screening-filter-decision')?.value || 'pending');
        const q = String(byId('screening-filter-keyword')?.value || '').trim();
        const params = new URLSearchParams({ decision, limit: '50' });
        if (q) params.set('q', q);
        try {
            const res = await fetch(`/screening/queue?${params.toString()}`);
            const data = await res.json();
            screeningItems = Array.isArray(data?.items) ? data.items : [];
            updatePendingBadge(data?.pending_count || 0);
            if (screeningSelectedIndex >= screeningItems.length) {
                screeningSelectedIndex = screeningItems.length - 1;
            }
            renderScreeningList();
        } catch (err) {
            notify(`加载检片队列失败：${err.message || err}`, 'error');
        }
    };

    window.selectScreeningIndex = function (idx) {
        if (idx < 0 || idx >= screeningItems.length) return;
        screeningSelectedIndex = idx;
        renderScreeningList();
    };

    window.pickScreeningFolder = function () {
        if (typeof openMonitorFolderModal === 'function') {
            openMonitorFolderModal('', '115', {
                onPick: (relPath) => {
                    const input = byId('sd-edit-savepath');
                    if (input) input.value = relPath || '';
                },
            });
        } else {
            notify('请直接填写 115 目录相对路径', 'info');
        }
    };

    window.saveSelectedScreeningEdit = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        const patch = {
            title: String(byId('sd-edit-title')?.value || '').trim(),
            tmdb_id: Number(byId('sd-edit-tmdb')?.value || 0),
            media_type: String(byId('sd-edit-type')?.value || 'movie'),
            year: Number(byId('sd-edit-year')?.value || 0),
            season: Number(byId('sd-edit-season')?.value || 0),
            episodes: String(byId('sd-edit-episodes')?.value || ''),
            target_savepath: String(byId('sd-edit-savepath')?.value || '').trim(),
        };
        try {
            const res = await fetch(`/screening/${item.id}/edit`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(patch),
            });
            const data = await res.json();
            if (!res.ok || !data?.ok) throw new Error(data?.error || '保存失败');
            screeningItems[screeningSelectedIndex] = data.item;
            renderScreeningList();
            notify('修正已保存', 'success');
        } catch (err) {
            notify(err.message || '保存修正失败', 'error');
        }
    };

    window.approveSelectedScreening = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        const savepath = String(byId('sd-edit-savepath')?.value || item.target_savepath || '').trim();
        try {
            const res = await fetch(`/screening/${item.id}/approve`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ target_savepath: savepath }),
            });
            const data = await res.json();
            if (data.idempotent_skip) {
                notify(`幂等跳过：条目已处于 ${data.checkpoint_stage}`, 'info');
            } else if (data.ok) {
                notify(`已批准入库（阶段：${data.checkpoint_stage}）`, 'success');
            } else {
                notify(`入库转入 ${data.checkpoint_stage}：${data.error || '请使用只读核验确认'}`, 'warn');
            }
            await window.refreshScreeningQueue();
        } catch (err) {
            notify(`批准失败：${err.message || err}`, 'error');
        }
    };

    window.rejectSelectedScreening = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        try {
            await fetch(`/screening/${item.id}/reject`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ reason: '人工忽略' }),
            });
            notify('已忽略该条目', 'info');
            await window.refreshScreeningQueue();
        } catch (err) {
            notify(`操作失败：${err.message || err}`, 'error');
        }
    };

    window.ignoreWorkSelectedScreening = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        try {
            await fetch(`/screening/${item.id}/ignore-work`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ reason: '检片台标记不再接收' }),
            });
            notify(`已将《${item.title}》加入不再接收名单`, 'info');
            await window.refreshScreeningQueue();
        } catch (err) {
            notify(`操作失败：${err.message || err}`, 'error');
        }
    };

    window.reparseSelectedScreening = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        try {
            const res = await fetch(`/screening/${item.id}/reparse`, { method: 'POST' });
            const data = await res.json();
            if (data?.ok && data.item) {
                screeningItems[screeningSelectedIndex] = data.item;
                renderScreeningList();
                notify('重新识别完成', 'success');
            }
        } catch (err) {
            notify(`重新识别失败：${err.message || err}`, 'error');
        }
    };

    window.reconcileSelectedScreening = async function () {
        const item = screeningItems[screeningSelectedIndex];
        if (!item) return;
        try {
            const res = await fetch(`/screening/${item.id}/reconcile`, { method: 'POST' });
            const data = await res.json();
            notify(`只读核验完成：状态 ${data?.checkpoint_stage || ''}`, 'info');
            await window.refreshScreeningQueue();
        } catch (err) {
            notify(`只读核验失败：${err.message || err}`, 'error');
        }
    };

    window.batchApproveVisibleScreening = async function () {
        const ids = screeningItems.filter(i => i.decision === 'pending').map(i => i.id);
        if (!ids.length) {
            notify('当前页没有待审批条目', 'info');
            return;
        }
        try {
            const res = await fetch('/screening/batch-approve', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids }),
            });
            const data = await res.json();
            const okCount = (data?.results || []).filter(r => r.ok).length;
            notify(`批量批准完成：成功 ${okCount}/${ids.length}`, 'success');
            await window.refreshScreeningQueue();
        } catch (err) {
            notify(`批量批准失败：${err.message || err}`, 'error');
        }
    };

    window.toggleIgnoredWorksDrawer = async function (forceState) {
        const drawer = byId('screening-ignored-drawer');
        if (!drawer) return;
        const shouldOpen = typeof forceState === 'boolean' ? forceState : drawer.classList.contains('hidden');
        drawer.classList.toggle('hidden', !shouldOpen);
        if (!shouldOpen) return;
        const listEl = byId('screening-ignored-list');
        if (!listEl) return;
        try {
            const res = await fetch('/screening/ignored-works');
            const data = await res.json();
            const rows = Array.isArray(data?.items) ? data.items : [];
            if (!rows.length) {
                listEl.innerHTML = '<div class="text-slate-400">暂无不再接收的作品。</div>';
                return;
            }
            listEl.innerHTML = rows.map(w => `
                <div class="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/70 px-2.5 py-1.5">
                    <span>${esc(w.title || w.normalized_title)} ${w.tmdb_id ? `(TMDB ${w.tmdb_id})` : ''}</span>
                    <button type="button" onclick="restoreIgnoredWork(${w.id})" class="text-sky-300 hover:underline">恢复接收</button>
                </div>
            `).join('');
        } catch (err) {
            listEl.innerHTML = `<div class="text-rose-300">加载失败：${esc(err.message || err)}</div>`;
        }
    };

    window.restoreIgnoredWork = async function (workId) {
        try {
            await fetch(`/screening/ignored-works/${workId}`, { method: 'DELETE' });
            notify('已恢复接收该作品', 'success');
            await window.toggleIgnoredWorksDrawer(true);
        } catch (err) {
            notify(`恢复失败：${err.message || err}`, 'error');
        }
    };

    // 键盘流快捷键：仅在检片台页面激活且焦点不在输入框内时响应
    document.addEventListener('keydown', (evt) => {
        const page = byId('page-screening');
        if (!page || page.classList.contains('hidden')) return;
        const tag = String(evt.target?.tagName || '').toLowerCase();
        if (tag === 'input' || tag === 'textarea' || tag === 'select' || evt.target?.isContentEditable) return;
        if (evt.metaKey || evt.ctrlKey || evt.altKey) return;
        const key = String(evt.key || '').toLowerCase();
        if (key === 'j') {
            evt.preventDefault();
            if (screeningItems.length) window.selectScreeningIndex(Math.min(screeningItems.length - 1, screeningSelectedIndex + 1));
        } else if (key === 'k') {
            evt.preventDefault();
            if (screeningItems.length) window.selectScreeningIndex(Math.max(0, screeningSelectedIndex - 1));
        } else if (key === 'enter') {
            evt.preventDefault();
            void window.approveSelectedScreening();
        } else if (key === 'x') {
            evt.preventDefault();
            void window.rejectSelectedScreening();
        } else if (key === 'e') {
            evt.preventDefault();
            byId('sd-edit-title')?.focus();
        }
    });
})();
