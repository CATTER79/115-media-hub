/**
 * Phase 3: 本地 .strm 库存增量扫描与 35mm 逐集缺集进度轨面板（Reelay 风格）。
 */
(function () {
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

    window.scanLocalStrmInventory = async function () {
        const btn = document.getElementById('local-inv-scan-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch('/subscription/inventory/scan', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || !data?.ok) {
                throw new Error(data?.msg || data?.error || '扫描失败');
            }
            const s = data.summary || {};
            notify(
                `本地 STRM 索引更新完成：新增/更新 ${Number(data.added_or_updated || 0)}，电影 ${Number(s.movie_count || 0)} 部，剧集 ${Number(s.tv_episode_count || 0)} 集（耗时 ${Number(data.elapsed_ms || 0)}ms）`,
                'success',
            );
        } catch (err) {
            notify(`扫描本地库存失败：${err.message || err}`, 'error');
        } finally {
            if (btn) btn.disabled = false;
        }
    };

    window.openMissingEpisodeTrackPanel = function (preferredTaskName = '') {
        const panel = document.getElementById('subscription-episode-track-panel');
        const select = document.getElementById('episode-track-task-select');
        if (!panel || !select) return;
        panel.classList.remove('hidden');
        const tasks = Array.isArray(window.subscriptionState?.tasks)
            ? window.subscriptionState.tasks
            : (typeof subscriptionState !== 'undefined' && Array.isArray(subscriptionState.tasks) ? subscriptionState.tasks : []);
        const tvTasks = tasks.filter(t => String(t?.media_type || '').toLowerCase() === 'tv');
        if (!tvTasks.length) {
            select.innerHTML = '<option value="">暂无剧集订阅</option>';
            const body = document.getElementById('episode-track-body');
            if (body) body.innerHTML = '<div class="text-slate-400">当前没有剧集类订阅任务。</div>';
            return;
        }
        select.innerHTML = tvTasks.map(t => `<option value="${esc(t.name)}">${esc(t.name)} (S${String(t.season || 1).padStart(2, '0')})</option>`).join('');
        if (preferredTaskName && tvTasks.some(t => t.name === preferredTaskName)) {
            select.value = preferredTaskName;
        }
        void window.loadSelectedEpisodeTrack();
    };

    window.jumpToTargetedMissingSearch = function (keyword) {
        const kw = String(keyword || '').trim();
        if (!kw) return;
        if (typeof switchTab === 'function') switchTab('resource');
        const input = document.getElementById('resource-search-input');
        if (input) input.value = kw;
        if (typeof setResourceSearchSource === 'function') {
            setResourceSearchSource('all');
        } else if (typeof searchResources === 'function') {
            void searchResources();
        }
    };

    window.loadSelectedEpisodeTrack = async function () {
        const select = document.getElementById('episode-track-task-select');
        const body = document.getElementById('episode-track-body');
        if (!select || !body) return;
        const name = String(select.value || '').trim();
        if (!name) return;
        body.innerHTML = '<div class="text-slate-400">正在汇总本地 STRM 与订阅台账...</div>';
        try {
            const res = await fetch(`/subscription/episode_track?name=${encodeURIComponent(name)}`);
            const data = await res.json();
            if (!res.ok || !data?.ok) {
                body.innerHTML = `<div class="text-rose-300">${esc(data?.msg || '读取失败')}</div>`;
                return;
            }
            const track = Array.isArray(data.track) ? data.track : [];
            const missingRanges = Array.isArray(data.missing_ranges) ? data.missing_ranges : [];
            const targeted = Array.isArray(data.targeted_keywords) ? data.targeted_keywords : [];
            const cells = track.map(cell => {
                const epLabel = `E${String(cell.episode).padStart(2, '0')}`;
                const cls = cell.state === 'owned'
                    ? 'bg-emerald-500/25 border-emerald-500/50 text-emerald-200'
                    : cell.state === 'missing'
                        ? 'bg-rose-500/25 border-rose-500/50 text-rose-200'
                        : 'bg-slate-800 border-slate-700 text-slate-400';
                return `<span class="inline-flex items-center justify-center rounded-md border px-2 py-0.5 text-[11px] font-mono ${cls}">${epLabel}</span>`;
            }).join('');
            const targetedBtns = targeted.map(kw =>
                `<button type="button" onclick="jumpToTargetedMissingSearch('${esc(kw).replace(/'/g, "\\'")}')" class="rounded-lg border border-sky-500/40 bg-sky-500/15 hover:bg-sky-500/25 px-2.5 py-1 text-[11px] text-sky-200">定向搜：${esc(kw)}</button>`
            ).join('');
            body.innerHTML = `
                <div class="flex flex-wrap items-center gap-3 text-xs">
                    <span class="text-emerald-300">已入库：${Number(data.owned_count || 0)} 集</span>
                    <span class="text-rose-300">缺集：${Number(data.missing_count || 0)} 集 ${missingRanges.length ? `（${esc(missingRanges.join('、'))}）` : ''}</span>
                    <span class="text-slate-400">总集数：${Number(data.total_episodes || 0)}</span>
                </div>
                <div class="flex flex-wrap gap-1.5 mt-2">${cells || '<span class="text-slate-400">暂无总集数信息（请绑定 TMDB）</span>'}</div>
                ${targetedBtns ? `<div class="flex flex-wrap items-center gap-2 mt-3 pt-2 border-t border-slate-800"><span class="text-slate-400">一键定向补缺：</span>${targetedBtns}</div>` : ''}
            `;
        } catch (err) {
            body.innerHTML = `<div class="text-rose-300">加载失败：${esc(err.message || err)}</div>`;
        }
    };
})();
