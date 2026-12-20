// ==UserScript==
// @name         LLM Local Bridge Async Notifier (v5.0.0 - Gemini Web MCP)
// @namespace    https://local.bridge/
// @version      5.0.0
// @description  Clean async job auto-notifier for Gemini Web MCP connectors. No system prompt injection; auto-types completion notifications with safe draft protection, leader-tab leasing, DOM diagnostics, and Windows Toast fallback.
// @match        https://gemini.google.com/*
// @noframes
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_xmlhttpRequest
// @grant        GM_setClipboard
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function () {
    'use strict';

    if (window.__llm_bridge_notifier_v5__) {
        return;
    }
    window.__llm_bridge_notifier_v5__ = true;

    const DEFAULT_BASE_URL = 'http://127.0.0.1:8001';
    const POLL_INTERVAL_MS = 2500;
    const SEND_ENABLE_WAIT_MS = 4000;
    const SUBMIT_VERIFY_MS = 1200;

    // 2026 Gemini Web selectors aligned with live gem-menu / rich-textarea DOM
    const PROMPT_INPUT_SELECTORS = [
        'div.ql-editor[contenteditable="true"]',
        'rich-textarea div[contenteditable="true"]',
        'div[role="textbox"][contenteditable="true"]',
        'textarea[aria-label*="prompt" i]',
        'textarea[aria-label*="Enter" i]',
        'textarea[placeholder*="Gemini" i]',
    ];

    const SEND_BUTTON_SELECTORS = [
        'button[aria-label="Send message"]',
        'button[aria-label*="Send" i]',
        'button[aria-label*="傳送"]',
        'button[aria-label*="發送"]',
        'button[aria-label*="发送"]',
        'button[aria-label*="提交"]',
        'button[data-test-id*="send" i]',
        'button.send-button',
        '.send-button-container button',
        'button:has(mat-icon[fonticon*="send" i])',
        'button:has(mat-icon[data-mat-icon-name*="send" i])',
        'button:has(mat-icon[fonticon*="arrow_up" i])',
    ];

    const STOP_BUTTON_SELECTORS = [
        'button[aria-label*="Stop response" i]',
        'button[aria-label*="Stop generating" i]',
        'button[aria-label*="Stop" i]',
        'button[aria-label*="停止"]',
        'button.stop-button',
    ];

    const RESPONSE_CONTAINER_SELECTORS = [
        'model-response',
        'message-content',
        '[data-test-id="model-response"]',
        '.model-response-text',
    ];

    let baseUrl = (GM_getValue('bridge_mcp_url', DEFAULT_BASE_URL) || DEFAULT_BASE_URL).replace(/\/+$/, '');
    let notifyToken = GM_getValue('bridge_notify_token', '') || GM_getValue('session_token', '');
    let autoSendEnabled = GM_getValue('bridge_auto_send', true);

    const clientId = (() => {
        try {
            let id = sessionStorage.getItem('bridge_notifier_tab_id');
            if (!id) {
                id = 'tab_' + Math.random().toString(36).slice(2, 10);
                sessionStorage.setItem('bridge_notifier_tab_id', id);
            }
            return id;
        } catch (_) {
            return 'tab_' + Math.random().toString(36).slice(2, 10);
        }
    })();

    let connState = notifyToken ? 'connecting' : 'no_token'; // connected | connecting | offline | auth_error | no_token
    let isLeader = false;
    let isSending = false;
    let panelExpanded = false;
    let recentUndelivered = [];
    let lastStatusMsg = '';

    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    function isVisible(el) {
        if (!el || !el.isConnected) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
            return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    }

    function queryFirstVisible(selectors, root = document) {
        for (const sel of selectors) {
            let nodes = [];
            try {
                nodes = root.querySelectorAll(sel);
            } catch (_) {
                continue;
            }
            for (const el of nodes) {
                if (el.closest('bard-sidenav, nav, [role="navigation"]')) continue;
                if (isVisible(el)) return { el, selector: sel };
            }
        }
        return null;
    }

    function countResponses() {
        for (const sel of RESPONSE_CONTAINER_SELECTORS) {
            const nodes = document.querySelectorAll(sel);
            if (nodes.length > 0) return nodes.length;
        }
        return 0;
    }

    function hasConversationId() {
        return /\/app\/[a-zA-Z0-9_-]+/.test(location.pathname) || /\/gem\/[^/]+\/[a-zA-Z0-9_-]+/.test(location.pathname);
    }

    function getInputEl() {
        return queryFirstVisible(PROMPT_INPUT_SELECTORS);
    }

    function getSendBtn(inputEl) {
        if (inputEl) {
            const box = inputEl.closest('input-area-v2, .input-area, .input-area-container, [class*="input-box"], form') ||
                        inputEl.closest('rich-textarea')?.parentElement?.parentElement;
            if (box) {
                const scoped = queryFirstVisible(SEND_BUTTON_SELECTORS, box);
                if (scoped) return scoped;
            }
        }
        return queryFirstVisible(SEND_BUTTON_SELECTORS);
    }

    function getStopBtn() {
        return queryFirstVisible(STOP_BUTTON_SELECTORS);
    }

    function isStreaming() {
        const stop = getStopBtn();
        return Boolean(stop && !stop.el.disabled && stop.el.getAttribute('aria-disabled') !== 'true');
    }

    function getInputText(el) {
        if (!el) return '';
        if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
            return el.value || '';
        }
        return el.innerText || el.textContent || '';
    }

    function isButtonDisabled(btn) {
        if (!btn) return true;
        return Boolean(btn.disabled || btn.hasAttribute('disabled') || btn.getAttribute('aria-disabled') === 'true');
    }

    function insertTextIntoEditor(el, text) {
        el.focus();
        if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
            const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set
                        || Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
            if (setter) {
                setter.call(el, text);
            } else {
                el.value = text;
            }
            el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
            el.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
            return true;
        }

        // Preferred for Angular / Quill contenteditable editors so internal state stays in sync
        try {
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            sel.removeAllRanges();
            sel.addRange(range);
            if (document.execCommand && document.execCommand('insertText', false, text)) {
                if (getInputText(el).trim().length > 0) {
                    return true;
                }
            }
        } catch (_) {}

        // Fallback: build paragraph nodes + synthetic InputEvent
        try {
            while (el.firstChild) el.removeChild(el.firstChild);
            for (const line of text.split('\n')) {
                const p = document.createElement('p');
                if (line.length === 0) {
                    p.appendChild(document.createElement('br'));
                } else {
                    p.textContent = line;
                }
                el.appendChild(p);
            }
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            sel.removeAllRanges();
            sel.addRange(range);
            el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText', data: text }));
            el.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
            return getInputText(el).trim().length > 0;
        } catch (_) {
            return false;
        }
    }

    async function tryAutoSubmit(text, { ignoreDraft = false } = {}) {
        if (isStreaming()) {
            return { ok: false, reason: 'gemini_streaming' };
        }
        const inputFound = getInputEl();
        if (!inputFound) {
            return { ok: false, reason: 'input_not_found' };
        }
        const inputEl = inputFound.el;
        const existingDraft = getInputText(inputEl).trim();
        if (!ignoreDraft && existingDraft.length > 0) {
            return { ok: false, reason: 'user_draft_present' };
        }

        const prevResponses = countResponses();
        const prevConv = hasConversationId();

        const inserted = insertTextIntoEditor(inputEl, text);
        if (!inserted) {
            return { ok: false, reason: 'insert_failed' };
        }

        await sleep(300);

        const isSubmitted = () => {
            if (getInputText(inputEl).trim().length === 0) return true;
            if (isStreaming()) return true;
            if (countResponses() > prevResponses) return true;
            if (!prevConv && hasConversationId()) return true;
            return false;
        };

        // Wait until Send button becomes visible & enabled
        let sendBtn = null;
        const deadline = Date.now() + SEND_ENABLE_WAIT_MS;
        while (Date.now() < deadline) {
            const found = getSendBtn(inputEl);
            if (found && !isButtonDisabled(found.el)) {
                sendBtn = found.el;
                break;
            }
            await sleep(150);
        }

        // Attempt 1: Click Send button
        if (sendBtn) {
            sendBtn.click();
            await sleep(SUBMIT_VERIFY_MS);
            if (isSubmitted()) {
                return { ok: true, method: 'send_button' };
            }
        }

        // Attempt 2: Enter key fallback
        inputEl.focus();
        inputEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
        await sleep(SUBMIT_VERIFY_MS);
        if (isSubmitted()) {
            return { ok: true, method: 'enter_key' };
        }

        return { ok: false, reason: sendBtn ? 'submit_not_confirmed' : 'send_button_missing_or_disabled' };
    }

    function gmRequest(method, path, bodyObj = null) {
        return new Promise((resolve) => {
            if (!notifyToken) {
                resolve({ status: 0, ok: false, data: null, error: 'no_token' });
                return;
            }
            const headers = { Authorization: `Bearer ${notifyToken}` };
            let data;
            if (bodyObj !== null) {
                headers['Content-Type'] = 'application/json';
                data = JSON.stringify(bodyObj);
            }
            GM_xmlhttpRequest({
                method,
                url: `${baseUrl}${path}`,
                headers,
                data,
                timeout: 4000,
                onload(res) {
                    let parsed = null;
                    try {
                        parsed = JSON.parse(res.responseText);
                    } catch (_) {}
                    resolve({ status: res.status, ok: res.status >= 200 && res.status < 300, data: parsed });
                },
                onerror() {
                    resolve({ status: 0, ok: false, data: null, error: 'network_error' });
                },
                ontimeout() {
                    resolve({ status: 0, ok: false, data: null, error: 'timeout' });
                },
            });
        });
    }

    async function ackEvent(eventId, delivered, reason = '', releaseLease = false) {
        await gmRequest('POST', '/events/ack', {
            event_id: eventId,
            delivered,
            reason,
            client_id: clientId,
            release_lease: releaseLease,
        });
    }

    function runDomDiagnostics() {
        const inp = getInputEl();
        const send = getSendBtn(inp?.el || null);
        const stop = getStopBtn();
        const draftLen = inp ? getInputText(inp.el).trim().length : 0;
        const containerBtns = [];
        if (inp) {
            const box = inp.el.closest('input-area-v2, .input-area, .input-area-container, [class*="input-box"], form') ||
                        inp.el.closest('rich-textarea')?.parentElement?.parentElement;
            if (box) {
                for (const b of box.querySelectorAll('button')) {
                    const icon = b.querySelector('mat-icon');
                    containerBtns.push({
                        label: b.getAttribute('aria-label') || b.title || '',
                        testId: b.getAttribute('data-test-id') || '',
                        cls: (b.className || '').toString().slice(0, 60),
                        icon: icon ? (icon.getAttribute('fonticon') || icon.getAttribute('data-mat-icon-name') || (icon.textContent || '').trim()) : '',
                        disabled: isButtonDisabled(b),
                        visible: isVisible(b),
                    });
                }
            }
        }
        const report = {
            url: location.href,
            hasConv: hasConversationId(),
            input: inp ? { selector: inp.selector, draftLen } : null,
            sendButton: send ? { selector: send.selector, disabled: isButtonDisabled(send.el), label: send.el.getAttribute('aria-label') } : null,
            stopButton: stop ? { selector: stop.selector, disabled: isButtonDisabled(stop.el) } : null,
            inputAreaButtons: containerBtns,
            responses: countResponses(),
            isLeader,
            connState,
            autoSendEnabled,
        };
        console.log('[Bridge Notifier v5] DOM 診斷:', report);
        let sendLabel = send ? (isButtonDisabled(send.el) ? 'DISABLED' : 'OK') : 'MISS';
        if (!send && inp && draftLen === 0) {
            sendLabel = 'HIDDEN(輸入框為空，屬正常)';
        }
        const okText = `Input: ${inp ? 'OK' : 'MISS'} | Send: ${sendLabel} | Streaming: ${stop ? 'YES' : 'NO'}`;
        showBanner(okText, inp && (send || draftLen === 0) ? '#10b981' : '#f59e0b');
        lastStatusMsg = okText;
        renderWidget();
    }

    function copyText(text) {
        try {
            if (typeof GM_setClipboard === 'function') {
                GM_setClipboard(text, 'text');
            } else {
                navigator.clipboard.writeText(text);
            }
            showBanner('已複製通知內容', '#38bdf8');
        } catch (err) {
            showBanner(`複製失敗: ${err}`, '#ef4444');
        }
    }

    function showBanner(msg, color = '#38bdf8') {
        const existing = document.getElementById('bridge-notifier-banner');
        if (existing) existing.remove();
        const div = document.createElement('div');
        div.id = 'bridge-notifier-banner';
        div.style.cssText = `
            position: fixed; right: 16px; bottom: 56px; z-index: 2147483646;
            background: rgba(15, 23, 42, 0.94); color: #f8fafc;
            border: 1px solid ${color}; border-left: 4px solid ${color};
            padding: 8px 12px; border-radius: 8px; font: 12px/1.4 system-ui, sans-serif;
            box-shadow: 0 8px 24px rgba(0,0,0,0.35); max-width: 340px;
        `;
        div.textContent = msg;
        document.body.appendChild(div);
        setTimeout(() => div.remove(), 4500);
    }

    function configureToken() {
        const val = prompt(`請輸入 MCP_NOTIFY_TOKEN（留空則用 MCP_AUTH_TOKEN / SESSION_TOKEN）\n目前端點: ${baseUrl}`, notifyToken);
        if (val !== null) {
            notifyToken = val.trim();
            GM_setValue('bridge_notify_token', notifyToken);
            connState = notifyToken ? 'connecting' : 'no_token';
            renderWidget();
        }
    }

    function configureUrl() {
        const val = prompt('請輸入本機 MCP Server 網址（預設 http://127.0.0.1:8001）:', baseUrl);
        if (val !== null && val.trim()) {
            baseUrl = val.trim().replace(/\/+$/, '');
            GM_setValue('bridge_mcp_url', baseUrl);
            renderWidget();
        }
    }

    function toggleAutoSend() {
        autoSendEnabled = !autoSendEnabled;
        GM_setValue('bridge_auto_send', autoSendEnabled);
        renderWidget();
    }

    GM_registerMenuCommand('設定 Bridge Notify Token', configureToken);
    GM_registerMenuCommand('設定 Bridge MCP URL', configureUrl);
    GM_registerMenuCommand('切換自動打字送出', toggleAutoSend);
    GM_registerMenuCommand('執行 Gemini DOM 診斷', runDomDiagnostics);
    GM_registerMenuCommand('發送測試通知', async () => {
        const res = await gmRequest('POST', '/events/test');
        showBanner(res.ok ? '已送出測試通知，等待自動打字...' : `測試失敗 (HTTP ${res.status})`, res.ok ? '#10b981' : '#ef4444');
    });

    function createBtn(label, onClick, bg = '#1e293b') {
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = label;
        b.style.cssText = `
            background: ${bg}; color: #f8fafc; border: 1px solid #334155;
            border-radius: 6px; padding: 4px 8px; font-size: 11px; cursor: pointer;
        `;
        b.addEventListener('click', (e) => {
            e.stopPropagation();
            onClick();
        });
        return b;
    }

    function renderWidget() {
        if (!document.body) return;
        let root = document.getElementById('bridge-notifier-root');
        if (!root) {
            root = document.createElement('div');
            root.id = 'bridge-notifier-root';
            root.style.cssText = 'position:fixed;right:16px;bottom:14px;z-index:2147483645;font-family:system-ui,sans-serif;';
            document.body.appendChild(root);
        }
        while (root.firstChild) root.removeChild(root.firstChild);

        const dotColor = {
            connected: isLeader ? '#22c55e' : '#38bdf8',
            connecting: '#f59e0b',
            offline: '#ef4444',
            auth_error: '#ef4444',
            no_token: '#f59e0b',
        }[connState] || '#94a3b8';

        const stateText = {
            connected: isLeader ? 'Bridge 自動通知 (主)' : 'Bridge 已連線 (備)',
            connecting: 'Bridge 連線中',
            offline: 'Bridge 離線',
            auth_error: 'Token 錯誤',
            no_token: '未設 Token',
        }[connState] || connState;

        if (panelExpanded) {
            const panel = document.createElement('div');
            panel.style.cssText = `
                background: rgba(15, 23, 42, 0.96); color: #f8fafc;
                border: 1px solid #334155; border-radius: 10px;
                padding: 10px; margin-bottom: 6px; width: 280px;
                box-shadow: 0 12px 32px rgba(0,0,0,0.45); font-size: 12px;
            `;

            const header = document.createElement('div');
            header.style.cssText = 'display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;';
            const title = document.createElement('strong');
            title.textContent = 'Bridge Async Notifier v5';
            const closeBtn = createBtn('收起', () => { panelExpanded = false; renderWidget(); });
            header.append(title, closeBtn);
            panel.appendChild(header);

            const info = document.createElement('div');
            info.style.cssText = 'color:#cbd5e1;font-size:11px;margin-bottom:8px;line-height:1.4;';
            info.textContent = `${stateText} | ${baseUrl}${lastStatusMsg ? '\n' + lastStatusMsg : ''}`;
            panel.appendChild(info);

            const row = document.createElement('div');
            row.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;';
            row.append(
                createBtn(`自動打字: ${autoSendEnabled ? 'ON' : 'OFF'}`, toggleAutoSend, autoSendEnabled ? '#065f46' : '#334155'),
                createBtn('Token', configureToken),
                createBtn('URL', configureUrl),
                createBtn('DOM 診斷', runDomDiagnostics),
                createBtn('測試', async () => {
                    const res = await gmRequest('POST', '/events/test');
                    showBanner(res.ok ? '已送出測試通知' : `測試失敗 (HTTP ${res.status})`, res.ok ? '#10b981' : '#ef4444');
                }),
            );
            panel.appendChild(row);

            if (recentUndelivered.length > 0) {
                const listTitle = document.createElement('div');
                listTitle.style.cssText = 'color:#fbbf24;font-size:11px;margin:6px 0 4px;font-weight:600;';
                listTitle.textContent = `待處理通知 (${recentUndelivered.length})`;
                panel.appendChild(listTitle);

                for (const ev of recentUndelivered.slice(0, 5)) {
                    const item = document.createElement('div');
                    item.style.cssText = 'background:#0f172a;border:1px solid #334155;border-radius:6px;padding:6px;margin-bottom:6px;';
                    const meta = document.createElement('div');
                    meta.style.cssText = 'font-size:11px;color:#e2e8f0;margin-bottom:4px;';
                    meta.textContent = `[${ev.status}] ${ev.job_id} ${ev.tool ? `(${ev.tool})` : ''}`;
                    const err = ev.last_error ? document.createElement('div') : null;
                    if (err) {
                        err.style.cssText = 'font-size:10px;color:#fca5a5;margin-bottom:4px;';
                        err.textContent = `原因: ${ev.last_error}`;
                    }
                    const actions = document.createElement('div');
                    actions.style.cssText = 'display:flex;gap:6px;';
                    actions.append(
                        createBtn('複製', () => copyText(ev.message)),
                        createBtn('立即送出', async () => {
                            const r = await tryAutoSubmit(ev.message, { ignoreDraft: false });
                            if (r.ok) {
                                await ackEvent(ev.event_id, true, '');
                                showBanner(`已手動觸發送出: ${ev.job_id}`, '#22c55e');
                            } else {
                                showBanner(`送出失敗 (${r.reason})，已可改用複製貼上`, '#f59e0b');
                            }
                        }, '#1d4ed8'),
                    );
                    item.appendChild(meta);
                    if (err) item.appendChild(err);
                    item.appendChild(actions);
                    panel.appendChild(item);
                }
            }

            root.appendChild(panel);
        }

        const pill = document.createElement('button');
        pill.type = 'button';
        pill.style.cssText = `
            display: inline-flex; align-items: center; gap: 6px;
            background: rgba(15, 23, 42, 0.9); color: #f8fafc;
            border: 1px solid #334155; border-radius: 999px;
            padding: 5px 10px; font-size: 11px; cursor: pointer;
            box-shadow: 0 4px 14px rgba(0,0,0,0.3);
        `;
        const dot = document.createElement('span');
        dot.style.cssText = `width:8px;height:8px;border-radius:50%;background:${dotColor};display:inline-block;`;
        const label = document.createElement('span');
        const pendingSuffix = recentUndelivered.length > 0 ? ` (${recentUndelivered.length})` : '';
        label.textContent = `${stateText}${pendingSuffix}`;
        pill.append(dot, label);
        pill.addEventListener('click', () => {
            if (connState === 'no_token') {
                configureToken();
            } else {
                panelExpanded = !panelExpanded;
                renderWidget();
            }
        });
        root.appendChild(pill);
    }

    async function pollLoop() {
        if (!notifyToken) {
            connState = 'no_token';
            renderWidget();
            return;
        }
        if (isSending) return;

        const qs = new URLSearchParams({
            client_id: clientId,
            visible: document.visibilityState === 'visible' ? '1' : '0',
            has_conv: hasConversationId() ? '1' : '0',
            auto_send: autoSendEnabled ? '1' : '0',
            url: location.pathname,
        });

        const res = await gmRequest('GET', `/events/poll?${qs.toString()}`);
        if (res.status === 401 || res.status === 403) {
            connState = 'auth_error';
            renderWidget();
            return;
        }
        if (!res.ok || !res.data) {
            connState = 'offline';
            renderWidget();
            return;
        }

        connState = 'connected';
        isLeader = Boolean(res.data.is_leader);
        recentUndelivered = Array.isArray(res.data.recent_undelivered) ? res.data.recent_undelivered : [];
        const events = Array.isArray(res.data.events) ? res.data.events : [];
        renderWidget();

        if (!isLeader || events.length === 0) return;

        isSending = true;
        try {
            for (const ev of events) {
                if (!autoSendEnabled) {
                    await ackEvent(ev.event_id, false, 'auto_send_disabled', false);
                    showBanner(`背景任務完成（自動打字已關閉）: ${ev.job_id}`, '#f59e0b');
                    continue;
                }
                const sendRes = await tryAutoSubmit(ev.message, { ignoreDraft: false });
                if (sendRes.ok) {
                    await ackEvent(ev.event_id, true, '');
                    showBanner(`已自動通知 Gemini: ${ev.job_id} (${ev.status})`, '#22c55e');
                    lastStatusMsg = `上次成功: ${ev.job_id} (${sendRes.method})`;
                } else {
                    const release = sendRes.reason === 'gemini_streaming' || sendRes.reason === 'user_draft_present';
                    await ackEvent(ev.event_id, false, sendRes.reason, release);
                    showBanner(`無法自動送出 ${ev.job_id} (${sendRes.reason})，已觸發桌面通知`, '#f59e0b');
                    lastStatusMsg = `上次失敗: ${sendRes.reason}`;
                }
                renderWidget();
                await sleep(1000);
            }
        } finally {
            isSending = false;
        }
    }

    renderWidget();
    pollLoop();
    setInterval(pollLoop, POLL_INTERVAL_MS);
})();
