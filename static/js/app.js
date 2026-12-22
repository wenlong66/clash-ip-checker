/**
 * Clash IP Checker - Alpine.js Application
 */

function nodePicker(selection, getNodes) {
    return {
        selection,
        open: false,
        active: 0,
        above: false,
        listHeight: 480,
        get options() {
            return getNodes();
        },
        show() {
            this.active = Math.max(0, getNodes().indexOf(selection.node_name));
            const rect = this.$refs.trigger.getBoundingClientRect();
            const height = Math.min(480, window.innerHeight * 0.65);
            const below = window.innerHeight - rect.bottom - 12;
            const above = rect.top - 12;
            this.above = below < height + 18 && above > below;
            this.listHeight = Math.max(80, Math.min(height, (this.above ? above : below) - 18));
            this.open = true;
            this.$nextTick(() => {
                this.$refs.list.focus();
                this.reveal();
            });
        },
        close() {
            this.open = false;
            this.$refs.trigger.focus();
        },
        choose(name) {
            if (!name) return;
            selection.node_name = name;
            this.close();
        },
        move(step) {
            if (!this.open) { this.show(); return; }
            this.active = Math.max(0, Math.min(this.options.length - 1, this.active + step));
            this.$nextTick(() => this.reveal());
        },
        reveal() {
            this.$refs.list.querySelector(`[data-index="${this.active}"]`)?.scrollIntoView({ block: 'nearest' });
        },
        scroll(event) {
            const pixels = event.deltaY * (event.deltaMode === 1 ? 20 : event.deltaMode === 2 ? 240 : 1);
            this.$refs.list.scrollTop += Math.max(-32, Math.min(32, pixels));
        }
    };
}

function app() {
    return {
        // State
        yamlContent: '',
        config: {
            // 核心配置
            fast_mode: true,
            clash_api_url: 'http://127.0.0.1:9097',
            clash_api_secret: '',
            // 可选配置
            source: 'ping0',
            fallback: false,
            output_suffix: '_checked',
            selector_name: 'GLOBAL',
            headless: true,
            // 跳过关键词 (逗号分隔字符串)
            skip_keywords_str: '剩余,重置,到期,有效期,官网,网址,更新,公告,建议'
        },
        isRunning: false,
        isLoadingNodes: false,
        showProgress: false,
        progress: 0,
        total: 0,
        currentNode: '',
        nodes: [],
        selected: [],
        error: '',

        // Edit state
        editingId: null,
        editValue: '',

        // Export state
        isExporting: false,
        exportedYaml: '',
        exportFilename: '',
        exportUrl: '',
        exportImportUrl: '',
        importName: '',
        qingyunti: { loading: false, error: '', nodeCount: 0 },
        exportIsFailover: false,
        exportKind: '',
        exportTargets: { profiles: [], target_profile_id: '', loading: false, error: '' },
        exportUpdatedProfile: '',
        exportUpdatedProfileId: '',
        isRefreshingSubscription: false,
        subscriptionRefreshed: false,
        subscriptionRefreshError: '',
        isImporting: false,
        importSent: false,
        failoverSettingsRestored: false,
        failover: {
            profiles: [],
            primary: { profile_id: '', node_name: '' },
            backup: { profile_id: '', node_name: '' },
            backup2: { profile_id: '', node_name: '' },
            interval: 30,
            policy: 'loyalsoldier',
            name: '主备切换',
            target_profile_id: '',
            loading: false,
            loaded: false,
            error: ''
        },

        // CodeMirror editor instance
        editor: null,
        exportEditor: null,
        eventSource: null,  // SSE connection reference

        // Initialize CodeMirror (only once)
        init() {
            // Prevent double initialization
            if (this.editor) return;

            const container = document.getElementById('yaml-editor');
            if (!container || container.querySelector('.CodeMirror')) return;

            this.editor = CodeMirror(container, {
                mode: 'yaml',
                theme: 'material-darker',
                lineNumbers: true,
                lineWrapping: false,
                placeholder: 'proxies:\n  - name: HK 01\n    type: ss\n    server: example.com\n    ...'
            });

            // Sync editor content to yamlContent and scroll to top after paste
            this.editor.on('change', (cm, change) => {
                this.yamlContent = this.editor.getValue();
                // Scroll to first line after paste operation (delay to ensure it happens after render)
                if (change.origin === 'paste' || change.origin === 'setValue') {
                    setTimeout(() => {
                        cm.scrollTo(0, 0);
                        cm.setCursor(0, 0);
                    }, 10);
                }
            });

            // Cleanup SSE on page unload to prevent connection leaks
            window.addEventListener('beforeunload', () => {
                if (this.eventSource) {
                    this.eventSource.close();
                    this.eventSource = null;
                }
            });
        },

        isRechecking: false,  // Exclusive lock for recheck

        // Methods
        async loadNodes() {
            if (this.isRunning || this.isRechecking || this.isLoadingNodes) return;
            this.error = '';
            this.isLoadingNodes = true;
            try {
                const res = await fetch('/api/prepare', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ yaml_content: this.yamlContent, config: this.config })
                });
                const data = await res.json();
                if (!res.ok) {
                    this.error = typeof data.detail === 'string' ? data.detail : '加载节点失败，请检查配置';
                    return;
                }
                this.nodes = data.nodes;
                this.selected = this.nodes.map(node => node.id);
                this.progress = 0;
                this.total = 0;
                this.currentNode = '';
                this.showProgress = false;
            } catch (e) {
                this.error = `加载节点失败: ${e.message}`;
            } finally {
                this.isLoadingNodes = false;
            }
        },

        async startCheck() {
            if (this.isRunning || this.isRechecking || this.isLoadingNodes) return;
            this.error = '';
            if (!this.selected.length) {
                this.error = '请先加载节点并勾选需要检测的节点';
                return;
            }
            const nodeIds = this.selected.map(Number);
            this.isRunning = true;
            try {
                const res = await fetch('/api/start', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        yaml_content: this.yamlContent, config: this.config, node_ids: nodeIds
                    })
                });
                const data = await res.json();
                if (!res.ok) {
                    this.error = typeof data.detail === 'string' ? data.detail : '检测请求无效，请重新加载并选择节点';
                    this.isRunning = false;
                    return;
                }
                this.nodes = this.nodes.map(node => nodeIds.includes(node.id)
                    ? { ...node, status: 'pending', error: null } : node);
                this.progress = 0;
                this.total = data.total;
                this.currentNode = '';
                this.showProgress = true;
                this.connectSSE();
            } catch (e) {
                this.isRunning = false;
                this.error = `请求失败: ${e.message}`;
            }
        },

        connectSSE() {
            // Close existing connection if any
            if (this.eventSource) {
                this.eventSource.close();
            }

            this.eventSource = new EventSource('/api/progress');

            this.eventSource.onmessage = (event) => {
                const data = JSON.parse(event.data);

                if (data.type === 'progress') {
                    this.progress = data.progress;
                    this.currentNode = data.node?.original_name || '';
                    if (data.node) {
                        const idx = this.nodes.findIndex(n => n.id === data.node.id);
                        if (idx !== -1) {
                            this.nodes[idx] = data.node;
                        } else {
                            this.nodes.push(data.node);
                            this.selected.push(data.node.id);
                        }
                    }
                } else if (data.type === 'update') {
                    // Handle single node update
                    const idx = this.nodes.findIndex(n => n.id === data.node.id);
                    if (idx !== -1) {
                        this.nodes.splice(idx, 1, data.node);
                    }
                } else if (data.type === 'complete') {
                    this.isRunning = false;
                    this.currentNode = '';
                    this.eventSource.close();
                    this.eventSource = null;
                } else if (data.type === 'stopped') {
                    this.isRunning = false;
                    this.currentNode = '已停止';
                    this.eventSource.close();
                    this.eventSource = null;
                } else if (data.type === 'error') {
                    this.error = data.error || '检测失败';
                    console.error('Node error:', data);
                }
            };

            this.eventSource.onerror = () => {
                if (!this.isRunning && this.eventSource) {
                    this.eventSource.close();
                    this.eventSource = null;
                }
            };
        },

        async recheckNode(node, verifyPing0 = false) {
            if (this.isRunning || this.isRechecking) return;

            this.isRechecking = true;
            const originalName = node.name;
            node.name = verifyPing0 ? "请在弹出的 Ping0 窗口中完成验证（2 分钟内）" : "⏳ 检测中...";

            try {
                const res = await fetch(`/api/nodes/${node.id}/recheck`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        config: this.config, verify_ping0: verifyPing0
                    })
                });

                if (!res.ok) {
                    const data = await res.json();
                    const errMsg = typeof data.detail === 'object' ? JSON.stringify(data.detail) : (data.detail || '重测失败');
                    alert(errMsg);
                    // Revert name on failure if not updated via SSE/Response
                    const idx = this.nodes.findIndex(n => n.id === node.id);
                    if (idx !== -1) this.nodes[idx].name = originalName;
                } else {
                    const data = await res.json();
                    const idx = this.nodes.findIndex(n => n.id === data.node.id);
                    if (idx !== -1) {
                        this.nodes.splice(idx, 1, data.node);
                    }
                }

            } catch (e) {
                alert('请求失败: ' + e);
                const idx = this.nodes.findIndex(n => n.id === node.id);
                if (idx !== -1) this.nodes[idx].name = originalName;
            } finally {
                this.isRechecking = false;
            }
        },

        async stopCheck() {
            try {
                await fetch('/api/stop', { method: 'POST' });
                this.isRunning = false;
            } catch (e) {
                console.error('Stop failed:', e);
            }
        },

        // Selection
        selectAll() {
            this.selected = this.nodes.map(n => n.id);
        },

        selectNone() {
            this.selected = [];
        },

        toggleAll(e) {
            if (e.target.checked) {
                this.selectAll();
            } else {
                this.selectNone();
            }
        },

        // Edit
        startEdit(node) {
            this.editingId = node.id;
            this.editValue = node.name;
            this.$nextTick(() => {
                const input = document.querySelector('.inline-edit');
                if (input) input.focus();
            });
        },

        async saveEdit(node) {
            if (this.editValue.trim() && this.editValue !== node.name) {
                try {
                    await fetch(`/api/nodes/${node.id}`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name: this.editValue })
                    });
                    node.name = this.editValue;
                } catch (e) {
                    console.error('Save failed:', e);
                }
            }
            this.editingId = null;
        },

        cancelEdit() {
            this.editingId = null;
        },

        // Delete
        async deleteNode(node) {
            if (!confirm(`确定删除节点 "${node.original_name}"?`)) return;

            try {
                await fetch(`/api/nodes/${node.id}`, { method: 'DELETE' });
                this.nodes = this.nodes.filter(n => n.id !== node.id);
                this.selected = this.selected.filter(id => id !== node.id);
            } catch (e) {
                console.error('Delete failed:', e);
            }
        },

        // Risk color class based on percentage (Matches Python get_emoji logic)
        getRiskClass(risk) {
            if (!risk || risk === '❓' || risk === 'N/A') return '';
            const num = parseInt(risk);
            if (isNaN(num)) return '';

            if (num <= 10) return 'risk-white';
            if (num <= 30) return 'risk-green';
            if (num <= 50) return 'risk-yellow';
            if (num <= 70) return 'risk-orange';
            if (num <= 90) return 'risk-red';
            return 'risk-black';
        },

        // Shared users color class (Matches Python logic: <=10, <=100, <=1000, <=10000, >10000)
        getSharedClass(shared) {
            if (!shared || shared === 'N/A' || shared === '❓') return '';

            // Extract numbers from string (e.g. "100-500" -> [100, 500])
            const nums = String(shared).match(/\d+/g);
            if (!nums || nums.length === 0) return '';

            // Use the upper bound (last number) logic
            let upper = parseInt(nums[nums.length - 1]);

            // If contains '+', increment to push to next category (e.g. 10000+ -> 10001 -> Black)
            if (String(shared).includes('+')) {
                upper += 1;
            }

            if (upper <= 10) return 'shared-green';
            if (upper <= 100) return 'shared-yellow';
            if (upper <= 1000) return 'shared-orange';
            if (upper <= 10000) return 'shared-red';
            return 'shared-black';
        },

        initFailover() {
            try {
                const saved = JSON.parse(localStorage.getItem('clash-ip-checker.failover.v1'));
                if (saved && typeof saved === 'object' && !Array.isArray(saved)) {
                    for (const role of ['primary', 'backup', 'backup2']) {
                        const selection = saved[role];
                        if (typeof selection?.profile_id === 'string' && typeof selection?.node_name === 'string') {
                            this.failover[role] = { profile_id: selection.profile_id, node_name: selection.node_name };
                        }
                    }
                    if (typeof saved.name === 'string') this.failover.name = saved.name;
                    if ([30, 60, 300].includes(saved.interval)) this.failover.interval = saved.interval;
                    if (['loyalsoldier', 'qingyunti'].includes(saved.policy)) this.failover.policy = saved.policy;
                    if (typeof saved.target_profile_id === 'string') {
                        this.failover.target_profile_id = saved.target_profile_id;
                        this.failoverSettingsRestored = true;
                    }
                }
            } catch {}
            this.$watch('failover', () => this.saveFailoverSettings());
            return this.loadFailoverProfiles();
        },

        saveFailoverSettings() {
            const { primary, backup, backup2, interval, policy, name, target_profile_id } = this.failover;
            try {
                localStorage.setItem('clash-ip-checker.failover.v1', JSON.stringify({
                    primary, backup, backup2, interval, policy, name, target_profile_id
                }));
            } catch {}
        },

        failoverNodes(selection) {
            return this.failover.profiles.find(profile => profile.id === selection.profile_id)?.nodes || [];
        },

        get failoverTargets() {
            return this.failover.profiles.filter(profile => profile.export_filename);
        },

        get canGenerateFailover() {
            const { primary, backup, backup2 } = this.failover;
            const selections = [primary, backup];
            if (backup2.profile_id || backup2.node_name) selections.push(backup2);
            return selections.every(selection => this.failoverNodes(selection).includes(selection.node_name))
                && !this.duplicateFailoverNodes;
        },

        get duplicateFailoverNodes() {
            const selections = [this.failover.primary, this.failover.backup, this.failover.backup2]
                .filter(selection => selection.node_name);
            return new Set(selections.map(selection => JSON.stringify([selection.profile_id, selection.node_name]))).size !== selections.length;
        },

        async loadFailoverProfiles() {
            if (this.failover.loading) return;
            this.failover.loading = true;
            this.failover.error = '';
            try {
                const res = await fetch('/api/failover/profiles');
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || '读取订阅失败');
                const firstLoad = !this.failover.loaded;
                this.failover.profiles = data.profiles;
                if (firstLoad && !this.failoverSettingsRestored && this.failoverTargets.length === 1) {
                    this.failover.target_profile_id = this.failoverTargets[0].id;
                } else if (!this.failoverTargets.some(profile => profile.id === this.failover.target_profile_id)) {
                    this.failover.target_profile_id = '';
                }
                this.failover.loaded = true;
                for (const selection of [this.failover.primary, this.failover.backup, this.failover.backup2]) {
                    if (!data.profiles.some(profile => profile.id === selection.profile_id)) selection.profile_id = '';
                    if (!this.failoverNodes(selection).includes(selection.node_name)) selection.node_name = '';
                }
            } catch (e) {
                this.failover.error = e.message;
            } finally {
                this.failover.loading = false;
            }
        },

        async generateFailover() {
            if (this.isExporting || this.failover.loading || !this.canGenerateFailover) return;
            this.isExporting = true;
            this.failover.error = '';
            try {
                const res = await fetch('/api/failover/export', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        primary: this.failover.primary,
                        backup: this.failover.backup,
                        backup2: this.failover.backup2.node_name ? this.failover.backup2 : null,
                        interval: Number(this.failover.interval),
                        policy: this.failover.policy,
                        target_profile_id: this.failover.target_profile_id
                    })
                });
                const data = await res.json();
                if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '生成失败，请检查节点和检测间隔');
                await this.showExport(data, this.failover.name.trim() || '主备切换');
            } catch (e) {
                this.failover.error = e.message;
            } finally {
                this.isExporting = false;
            }
        },

        async exportQingyunti() {
            if (this.qingyunti.loading || this.isExporting || this.exportTargets.loading) return;
            this.qingyunti.loading = true;
            this.qingyunti.error = '';
            this.qingyunti.nodeCount = 0;
            try {
                const target = this.exportTargets.target_profile_id;
                const url = '/api/qingyunti/export' + (target ? `?target_profile_id=${encodeURIComponent(target)}` : '');
                const res = await fetch(url, { method: 'POST' });
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || '提取失败，请重试');
                await this.showExport(data, '梯子导出');
                this.qingyunti.nodeCount = data.node_count;
            } catch (e) {
                this.qingyunti.error = e.message;
            } finally {
                this.qingyunti.loading = false;
            }
        },

        // Export
        async loadExportTargets(kind) {
            if (this.exportTargets.loading || this.isExporting || this.qingyunti.loading) return;
            this.exportTargets.loading = true;
            this.exportTargets.error = '';
            try {
                const res = await fetch(`/api/failover/profiles?kind=${kind}`);
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || '读取已有配置失败');
                this.exportTargets.profiles = data.profiles.filter(profile => profile.export_filename);
                if (!this.exportTargets.profiles.some(profile => profile.id === this.exportTargets.target_profile_id)) {
                    this.exportTargets.target_profile_id = '';
                }
            } catch (e) {
                this.exportTargets.profiles = [];
                this.exportTargets.target_profile_id = '';
                this.exportTargets.error = e.message;
            } finally {
                this.exportTargets.loading = false;
            }
        },

        async exportYaml() {
            if (this.isExporting || this.exportTargets.loading) return;
            if (this.selected.length === 0) {
                alert('请先选择要导出的节点');
                return;
            }

            this.isExporting = true;
            try {
                const res = await fetch('/api/export', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ node_ids: this.selected, target_profile_id: this.exportTargets.target_profile_id })
                });

                const data = await res.json();
                if (!res.ok) {
                    throw new Error(data.detail || '导出请求失败');
                }
                await this.showExport(data);
            } catch (e) {
                alert(`导出失败: ${e.message}`);
            } finally {
                this.isExporting = false;
            }
        },

        async showExport(data, name = '') {
            this.exportedYaml = data.yaml;
            this.exportFilename = data.filename;
            this.exportUrl = data.url;
            this.exportImportUrl = data.import_url || '';
            this.importName = data.updated_profile || name || this.exportFilename.replace('.yaml', '');
            this.exportIsFailover = Boolean(data.failover);
            this.exportKind = data.export_kind || (data.failover ? 'failover' : '');
            this.exportUpdatedProfile = data.updated_profile || '';
            this.exportUpdatedProfileId = data.updated_profile_id || '';
            this.subscriptionRefreshed = false;
            this.subscriptionRefreshError = '';
            this.importSent = false;
            this.$refs.exportModal.showModal();

            await this.$nextTick(() => {
                const el = document.getElementById('export-editor');
                if (!el) return;
                el.innerHTML = '';
                const editor = CodeMirror(el, {
                    mode: 'yaml',
                    theme: 'material-darker',
                    lineNumbers: true,
                    readOnly: true,
                    lineWrapping: true,
                    value: this.exportedYaml
                });
                this.exportEditor = editor;
                // Refresh the raw instance so Alpine proxies do not alter CodeMirror internals.
                setTimeout(() => editor.refresh(), 50);
            });
        },

        downloadYaml() {
            const blob = new Blob([this.exportedYaml], { type: 'application/x-yaml' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = this.exportFilename;
            a.click();
            URL.revokeObjectURL(url);
        },

        async downloadShadowrocket(kind = 'nodes') {
            if (this.exportKind !== 'qingyunti' || !this.exportUrl || this.isExporting
                || !['nodes', 'rules'].includes(kind)) return;
            const filename = kind === 'rules' ? 'shadowrocket-rules.conf' : 'shadowrocket.txt';
            this.isExporting = true;
            try {
                const response = await fetch(`${this.exportUrl}/${filename}`);
                if (!response.ok) {
                    const data = await response.json();
                    throw new Error(data.detail || 'Shadowrocket 导出失败');
                }
                const url = URL.createObjectURL(await response.blob());
                const link = document.createElement('a');
                link.href = url;
                link.download = `qingyunti-${filename}`;
                link.click();
                URL.revokeObjectURL(url);
            } catch (error) {
                alert(error.message || '下载失败，请重新提取');
            } finally {
                this.isExporting = false;
            }
        },

        async copyYaml() {
            try {
                await navigator.clipboard.writeText(this.exportedYaml);
                alert('已复制到剪贴板');
            } catch (e) {
                alert('复制失败');
            }
        },

        async refreshClashSubscription() {
            const profileId = this.exportUpdatedProfileId;
            if (!profileId || this.isRefreshingSubscription || this.subscriptionRefreshed) return;
            const filename = this.exportFilename;
            const yaml = this.exportedYaml;
            const isCurrentExport = () => this.exportFilename === filename && this.exportedYaml === yaml;
            this.isRefreshingSubscription = true;
            this.subscriptionRefreshError = '';
            try {
                const res = await fetch(`/api/failover/profiles/${encodeURIComponent(profileId)}/refresh`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ kind: this.exportKind, filename })
                });
                if (res.status !== 204) {
                    const data = await res.json().catch(() => ({}));
                    throw new Error(typeof data.detail === 'string' ? data.detail : '更新订阅失败，请重试');
                }
                if (isCurrentExport()) this.subscriptionRefreshed = true;
            } catch (e) {
                if (isCurrentExport()) this.subscriptionRefreshError = e.message;
            } finally {
                this.isRefreshingSubscription = false;
            }
        },

        async importToClash() {
            if (this.isImporting || this.importSent || this.exportUpdatedProfile) return;
            if (!this.exportUrl) {
                alert('未找到导出链接');
                return;
            }
            if (this.exportIsFailover || this.exportKind) {
                this.isImporting = true;
                try {
                    const query = this.exportKind && this.exportKind !== 'failover' ? `?kind=${this.exportKind}` : '';
                    const res = await fetch('/api/failover/profiles' + query);
                    const data = await res.json();
                    if (!res.ok) throw new Error(data.detail || '读取已有配置失败');
                    const existing = data.profiles.find(profile => profile.export_filename === this.exportFilename);
                    if (existing) {
                        this.exportUpdatedProfile = existing.name;
                        this.exportUpdatedProfileId = existing.id || '';
                        this.importName = existing.name;
                        if (!this.exportKind && this.exportIsFailover) this.exportKind = 'failover';
                        return;
                    }
                } catch (e) {
                    alert(`未导入：${e.message}`);
                    return;
                } finally {
                    this.isImporting = false;
                }
            }
            if (!this.exportImportUrl) {
                alert('未检测到可用的本机局域网 IP，请连接局域网并重启网页服务；仍可下载 YAML');
                return;
            }
            const fullUrl = encodeURIComponent(this.exportImportUrl);
            const name = encodeURIComponent(this.importName.trim() || this.exportFilename.replace('.yaml', ''));
            // Schema: clash://install-config?url=xxx&name=xxx
            this.importSent = Boolean(this.exportIsFailover || this.exportKind);
            window.location.href = `clash://install-config?url=${fullUrl}&name=${name}`;
        }
    };
}
