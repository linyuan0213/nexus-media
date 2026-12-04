/** CookieCloud 插件前端：同步记录。 */

export default function (host) {
  const { h, ref, onMounted } = host.Vue;
  const { NButton, NDataTable } = host.NaiveUI;
  const { IconifyIcon, PageHeader, PluginUI } = host;
  const rc = host.api;

  const SyncHistoryPage = {
    name: 'SyncHistoryPage',
    setup() {
      const loading = ref(false);
      const records = ref([]);

      async function fetchData() {
        loading.value = true;
        try {
          records.value =
            (await rc.get(
              '/plugin-framework/plugins/cookiecloud/data/sync_history.json',
            )) || [];
        } catch (error) {
          console.error('[CookieCloud]', error);
        } finally {
          loading.value = false;
        }
      }

      onMounted(fetchData);

      function badgeTone(status) {
        if (status === '成功') return 'success';
        if (status === '失败') return 'danger';
        return 'warning';
      }

      function renderBadge(text, tone) {
        return h(PluginUI.Badge, { tone }, { default: () => text });
      }

      const columns = [
        {
          title: '操作',
          key: 'action',
          width: 110,
          render: (row) => renderBadge(row.action, 'primary'),
        },
        {
          title: '站点',
          key: 'site',
          minWidth: 180,
          render: (row) =>
            h('div', { class: 'plugin-stack' }, [
              h('strong', null, row.site || row.domain),
              row.reason
                ? h('span', { class: 'plugin-subtext' }, row.reason)
                : null,
            ]),
        },
        {
          title: '域名',
          key: 'domain',
          width: 200,
          render: (row) => h('code', { class: 'plugin-mono' }, row.domain),
        },
        {
          title: '状态',
          key: 'status',
          width: 90,
          align: 'center',
          render: (row) => renderBadge(row.status, badgeTone(row.status)),
        },
      ];

      function renderStats(record) {
        return h('div', { class: 'plugin-summary' }, [
          h('span', { class: 'plugin-summary__meta' }, record.time),
          h('div', { class: 'plugin-summary__stats' }, [
            h(
              'span',
              { class: 'plugin-stat--success' },
              `更新 ${record.update_ok}`,
            ),
            h(
              'span',
              { class: 'plugin-stat--primary' },
              `新增 ${record.add_ok}`,
            ),
            h(
              'span',
              { class: 'plugin-stat--danger' },
              `失败 ${record.failed}`,
            ),
          ]),
        ]);
      }

      function renderRecord(record, index) {
        return h(
          PluginUI.Card,
          { key: record.time || index },
          {
            default: () => [
              renderStats(record),
              h('div', { class: 'plugin-table-wrap' }, [
                h(NDataTable, {
                  columns,
                  data: record.results || [],
                  size: 'small',
                  bordered: false,
                  pagination: false,
                  scrollX: 580,
                }),
              ]),
            ],
          },
        );
      }

      return () =>
        h(PluginUI.Page, null, {
          default: () => [
            h(
              PageHeader,
              {
                title: '同步记录',
                subtitle: 'CookieCloud 每次同步的更新、新增与失败结果',
              },
              {
                actions: () => [
                  h(
                    NButton,
                    {
                      loading: loading.value,
                      onClick: fetchData,
                    },
                    {
                      icon: () =>
                        IconifyIcon
                          ? h(IconifyIcon, {
                              icon: 'lucide:refresh-cw',
                              class: 'h-4 w-4',
                            })
                          : null,
                      default: () => '刷新',
                    },
                  ),
                ],
              },
            ),
            loading.value
              ? h(PluginUI.State, { type: 'loading', title: '加载同步记录' })
              : records.value.length === 0
                ? h(PluginUI.State, {
                    type: 'empty',
                    title: '暂无同步记录',
                    description:
                      '配置 CookieCloud 服务器后，运行一次同步即可查看结果',
                  })
                : h(
                    'div',
                    { class: 'plugin-list' },
                    records.value.map(renderRecord),
                  ),
          ],
        });
    },
  };

  return { SyncHistoryPage };
}
