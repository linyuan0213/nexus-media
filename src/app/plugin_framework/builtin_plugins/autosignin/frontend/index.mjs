/** AutoSignIn 插件前端：签到历史。 */

export default function (host) {
  const { h, ref, onMounted, computed } = host.Vue;
  const { NButton } = host.NaiveUI;
  const { IconifyIcon, PageHeader, PluginUI } = host;
  const rc = host.api;

  const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

  function parseDate(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
    if (!match) return null;
    const date = new Date(
      Number(match[1]),
      Number(match[2]) - 1,
      Number(match[3]),
    );
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function dateMeta(value) {
    const date = parseDate(value);
    if (!date) {
      return { label: String(value ?? '—'), full: '', day: '—' };
    }
    const today = new Date();
    const yesterday = new Date(today);
    yesterday.setDate(yesterday.getDate() - 1);
    let label = `${date.getMonth() + 1}月${date.getDate()}日`;
    if (date.toDateString() === today.toDateString()) label = '今天';
    if (date.toDateString() === yesterday.toDateString()) label = '昨天';
    const isRelative = label === '今天' || label === '昨天';
    return {
      label,
      day: String(date.getDate()),
      full: isRelative
        ? `${date.getMonth() + 1}月${date.getDate()}日 · ${WEEKDAYS[date.getDay()]}`
        : WEEKDAYS[date.getDay()],
    };
  }

  function siteNames(siteIds, namesMap) {
    if (!Array.isArray(siteIds)) return [];
    return siteIds
      .map((id) => namesMap?.[id] || `站点 ${id}`)
      .filter(Boolean);
  }

  const HistoryPage = {
    name: 'SigninHistoryPage',
    setup() {
      const loading = ref(false);
      const errorMsg = ref('');
      const historyData = ref({});

      async function fetchData() {
        if (!rc) return;
        loading.value = true;
        errorMsg.value = '';
        try {
          const response = await rc.get(
            '/plugin-framework/plugins/autosignin/data/history.json',
            { params: { preserve_keys: true } },
          );
          const data =
            response?.data?.data ?? response?.data ?? response ?? {};
          historyData.value =
            data && typeof data === 'object' && !Array.isArray(data)
              ? data
              : {};
        } catch (error) {
          errorMsg.value = error?.message || '获取签到历史失败';
          console.error('[AutoSignIn] 获取签到历史失败:', error);
        } finally {
          loading.value = false;
        }
      }

      onMounted(fetchData);

      const sortedDates = computed(() =>
        Object.keys(historyData.value).sort((a, b) => b.localeCompare(a)),
      );

      const summary = computed(() => {
        let sign = 0;
        let retry = 0;
        for (const day of Object.values(historyData.value)) {
          sign += (day.sign || []).length;
          retry += (day.retry || []).length;
        }
        const total = sign + retry;
        return {
          days: sortedDates.value.length,
          sign,
          retry,
          rate: total > 0 ? Math.round((sign / total) * 100) : 100,
        };
      });

      function renderSites(items, tone) {
        if (!items.length) return null;
        return h('div', { class: 'plugin-signin-section' }, [
          h(
            'div',
            { class: 'plugin-signin-section__head' },
            tone === 'success'
              ? `已签到 ${items.length} 个站点`
              : `需重试 ${items.length} 个站点`,
          ),
          h(
            'div',
            { class: 'plugin-signin-sites' },
            items.map((name) =>
              h(
                'span',
                {
                  key: name,
                  class: [
                    'plugin-signin-site',
                    tone === 'warning' ? 'is-warning' : '',
                  ],
                  title: name,
                },
                [h('span', { class: 'plugin-signin-site__name' }, name)],
              ),
            ),
          ),
        ]);
      }

      function renderDay(date) {
        const record = historyData.value[date] || {};
        const meta = dateMeta(date);
        const names = record.names || {};
        const sign = siteNames(record.sign, names);
        const retry = siteNames(record.retry, names);
        return h('div', { class: 'plugin-signin-day', key: date }, [
          h('div', { class: 'plugin-signin-rail' }, [
            h('span', { class: 'plugin-signin-dot' }),
          ]),
          h(
            PluginUI.Card,
            { class: 'plugin-signin-card' },
            {
              default: () => [
                h('div', { class: 'plugin-signin-card__head' }, [
                  h('div', { class: 'plugin-signin-date' }, [
                    h('strong', { class: 'plugin-signin-date__label' }, meta.label),
                    h('span', { class: 'plugin-signin-date__full' }, meta.full),
                  ]),
                  h('div', { class: 'plugin-signin-counts' }, [
                    h(
                      'span',
                      { class: 'plugin-signin-count is-success' },
                      `${sign.length} 成功`,
                    ),
                    h(
                      'span',
                      { class: 'plugin-signin-count is-warning' },
                      `${retry.length} 重试`,
                    ),
                  ]),
                ]),
                renderSites(sign, 'success'),
                renderSites(retry, 'warning'),
                !sign.length && !retry.length
                  ? h('div', { class: 'plugin-subtext' }, '当日无签到记录')
                  : null,
              ],
            },
          ),
        ]);
      }

      function renderSummary() {
        return h(
          PluginUI.Card,
          { class: 'plugin-signin-summary' },
          {
            default: () => [
              h('div', { class: 'plugin-signin-summary__intro' }, [
                h('span', { class: 'plugin-signin-summary__eyebrow' }, '签到概览'),
                h(
                  'strong',
                  { class: 'plugin-signin-summary__title' },
                  `${summary.value.days} 天记录`,
                ),
              ]),
              h('div', { class: 'plugin-signin-summary__metrics' }, [
                h('div', { class: 'plugin-signin-summary__metric' }, [
                  h('span', { class: 'plugin-signin-summary__label' }, '累计签到'),
                  h(
                    'strong',
                    { class: 'plugin-signin-summary__value is-success' },
                    String(summary.value.sign),
                  ),
                ]),
                h('div', { class: 'plugin-signin-summary__metric' }, [
                  h('span', { class: 'plugin-signin-summary__label' }, '需重试'),
                  h(
                    'strong',
                    { class: 'plugin-signin-summary__value is-warning' },
                    String(summary.value.retry),
                  ),
                ]),
                h('div', { class: 'plugin-signin-summary__metric' }, [
                  h('span', { class: 'plugin-signin-summary__label' }, '综合成功率'),
                  h(
                    'strong',
                    { class: 'plugin-signin-summary__value' },
                    `${summary.value.rate}%`,
                  ),
                ]),
              ]),
              h('div', { class: 'plugin-signin-summary__progress' }, [
                h('div', { class: 'plugin-signin-summary__progress-head' }, [
                  h('span', null, '签到成功率'),
                  h('strong', null, `${summary.value.rate}%`),
                ]),
                h('div', { class: 'plugin-signin-summary__track' }, [
                  h('div', {
                    class: 'plugin-signin-summary__bar',
                    style: { width: `${summary.value.rate}%` },
                  }),
                ]),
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
                title: '签到历史',
                subtitle: '按天查看签到结果与需要重试的站点',
              },
              {
                actions: () => [
                  h(
                    NButton,
                    { loading: loading.value, onClick: fetchData },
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
              ? h(PluginUI.State, { type: 'loading', title: '加载签到历史' })
              : errorMsg.value
                ? h(PluginUI.State, {
                    type: 'error',
                    title: '签到历史加载失败',
                    description: errorMsg.value,
                    onRetry: fetchData,
                  })
                : sortedDates.value.length === 0
                  ? h(PluginUI.State, {
                      type: 'empty',
                      title: '暂无签到记录',
                      description: '运行签到任务后，签到记录将显示在这里',
                    })
                  : [
                      renderSummary(),
                      h(
                        'div',
                        { class: 'plugin-signin-timeline' },
                        sortedDates.value.map(renderDay),
                      ),
                    ],
          ],
        });
    },
  };

  return { HistoryPage };
}
