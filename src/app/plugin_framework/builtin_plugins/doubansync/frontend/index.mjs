/** DoubanSync 插件前端：同步历史。 */

export default function (host) {
  const { h, ref, onMounted, computed } = host.Vue;
  const { NButton } = host.NaiveUI;
  const { IconifyIcon, PageHeader, PluginUI, getImgUrl } = host;
  const rc = host.api;

  const STATE_LABELS = {
    DOWNLOADED: '订阅完成',
    RSS: '已订阅',
    NEW: '新增',
    SEARCH_FAILED: '搜索失败',
    RSS_FAILED: '订阅失败',
    FAILED: '失败',
  };

  const TYPE_LABEL = { movie: '电影', tv: '剧集' };

  const DoubanHistoryPage = {
    name: 'DoubanHistoryPage',
    setup() {
      const loading = ref(false);
      const syncing = ref(false);
      const subscribing = ref({});
      const activeId = ref(null);
      const records = ref([]);

      async function fetchData() {
        if (!rc) return;
        loading.value = true;
        try {
          const response = await rc.get(
            '/plugin-framework/plugins/doubansync/data/history.json',
          );
          const data = response?.data?.data ?? response?.data ?? response ?? [];
          records.value = Array.isArray(data) ? data : [];
        } catch (error) {
          console.error('[DoubanSync] 获取历史记录失败:', error);
        } finally {
          loading.value = false;
        }
      }

      onMounted(fetchData);

      async function subscribeItem(item) {
        if (!rc || subscribing.value[item.id]) return;
        subscribing.value = { ...subscribing.value, [item.id]: true };
        try {
          const response = await rc.post(
            '/plugin-framework/plugins/doubansync/api/subscribe',
            { douban_id: item.id },
          );
          const result =
            response?.data?.data ?? response?.data ?? response ?? {};
          if (!result.success) {
            host.message?.error(result.message || '订阅失败');
            return;
          }
          records.value = records.value.map((row) =>
            String(row.id) === String(item.id)
              ? { ...row, state: result.state || 'RSS' }
              : row,
          );
          host.message?.success(result.message || '订阅成功');
        } catch (error) {
          console.error('[DoubanSync] 订阅失败:', error);
          host.message?.error(error?.message || '订阅失败');
        } finally {
          subscribing.value = { ...subscribing.value, [item.id]: false };
        }
      }

      async function handleDelete(item) {
        if (!rc) return;
        if (!confirm(`确认删除 ${item.name}？`)) return;
        try {
          await rc.delete(
            `/plugin-framework/plugins/doubansync/data/history.json/${item.id}`,
          );
          activeId.value = null;
          fetchData();
        } catch (error) {
          console.error('[DoubanSync] 删除失败:', error);
        }
      }

      async function handleSync() {
        if (!rc) return;
        syncing.value = true;
        try {
          await rc.post('/plugin-framework/plugins/doubansync/run', {});
        } finally {
          syncing.value = false;
        }
      }

      const subtitle = computed(() =>
        records.value.length
          ? `${records.value.length} 条同步记录`
          : '豆瓣想看、在看与看过的同步结果',
      );

      function openSubject(item) {
        if (!item.id) return;
        window.open(
          `https://movie.douban.com/subject/${item.id}/`,
          '_blank',
          'noopener',
        );
      }

      function openSearch(item) {
        const params = new URLSearchParams({
          s: item.name || String(item.id),
          from: 'discovery',
          media_type: item.type === 'movie' ? 'movie' : 'tv',
        });
        window.location.assign(`/media/search?${params.toString()}`);
      }

      function isTouchView() {
        return window.matchMedia('(hover: none)').matches;
      }

      function handleCardClick(item) {
        if (!isTouchView()) {
          openSubject(item);
          return;
        }
        if (activeId.value === item.id) {
          activeId.value = null;
          openSubject(item);
        } else {
          activeId.value = item.id;
        }
      }

      function renderStatus(item, label) {
        return h(
          'span',
          {
            class:
              'media-card-action media-card-action--status douban-card__status',
            title: label,
            'aria-label': label,
          },
          [
            IconifyIcon
              ? h(IconifyIcon, {
                  icon:
                    item.state === 'DOWNLOADED'
                      ? 'lucide:check'
                      : 'lucide:heart',
                  class: 'media-card-action__icon douban-card__status-icon',
                })
              : null,
          ],
        );
      }

      function renderActions(item, stateLabel) {
        const isSubscribing = !!subscribing.value[item.id];
        return h(
          'div',
          {
            class:
              'media-card-actions douban-card__actions',
            role: 'group',
            'aria-label': '豆瓣同步操作',
          },
          [
            h(
              'button',
              {
                type: 'button',
                class:
                  'media-card-action media-card-action--search douban-card__search',
                'aria-label': '搜索资源',
                onClick: (event) => {
                  event.stopPropagation();
                  openSearch(item);
                },
              },
              [
                IconifyIcon
                  ? h(IconifyIcon, {
                      icon: 'lucide:search',
                      class: 'media-card-action__icon',
                    })
                  : null,
              ],
            ),
            h('span', {
              class: 'media-card-action-sep douban-card__sep',
              'aria-hidden': 'true',
            }),
            item.state === 'NEW'
              ? h(
                  'button',
                  {
                    type: 'button',
                    class: 'media-card-action media-card-action--heart',
                    disabled: isSubscribing,
                    'aria-busy': isSubscribing,
                    'aria-label': '订阅',
                    onClick: (event) => {
                      event.stopPropagation();
                      subscribeItem(item);
                    },
                  },
                  [
                    IconifyIcon
                      ? h(IconifyIcon, {
                          icon: isSubscribing
                            ? 'lucide:loader-circle'
                            : 'lucide:heart',
                          class: [
                            'media-card-action__icon',
                            { 'is-spinning': isSubscribing },
                          ],
                        })
                      : null,
                  ],
                )
              : renderStatus(item, stateLabel),
            h('span', {
              class: 'media-card-action-sep douban-card__sep',
              'aria-hidden': 'true',
            }),
            h(
              'button',
              {
                type: 'button',
                class: 'media-card-action media-card-action--danger',
                title: '删除记录',
                'aria-label': '删除记录',
                onClick: (event) => {
                  event.stopPropagation();
                  handleDelete(item);
                },
              },
              [
                IconifyIcon
                  ? h(IconifyIcon, {
                      icon: 'lucide:trash-2',
                      class: 'media-card-action__icon',
                    })
                  : null,
              ],
            ),
          ],
        );
      }

      function renderCard(item) {
        const stateLabel = STATE_LABELS[item.state] || item.state || '处理中';
        const type = TYPE_LABEL[item.type] || item.type || '媒体';
        const rating = Number(item.rating);
        return h(
          PluginUI.Card,
          {
            key: item.id,
            class: ['douban-card', { 'is-active': activeId.value === item.id }],
            onClick: () => handleCardClick(item),
          },
          {
            default: () => [
              h('div', { class: 'douban-card__fallback' }, [
                IconifyIcon
                  ? h(IconifyIcon, { icon: 'lucide:film', class: 'h-8 w-8' })
                  : null,
              ]),
              item.image
                ? h('img', {
                    src: getImgUrl(item.image),
                    alt: item.name || '',
                    class: 'douban-card__poster',
                    loading: 'lazy',
                    decoding: 'async',
                    onError: (event) => {
                      event.target.style.display = 'none';
                    },
                  })
                : null,
              h('div', { class: 'douban-card__type' }, type),
              rating > 0
                ? h('div', { class: 'douban-card__rating' }, [
                    h(IconifyIcon, {
                      icon: 'lucide:star',
                      class: 'lucide-star',
                    }),
                    rating.toFixed(1),
                  ])
                : null,
              h('div', { class: 'douban-card__overlay' }, [
                h('div', { class: 'douban-card__source' }, '豆瓣'),
                h(
                  'div',
                  { class: 'douban-card__title', title: item.name },
                  item.name || '未命名',
                ),
                h(
                  'div',
                  { class: 'douban-card__meta' },
                  [item.year, type].filter(Boolean).join(' · '),
                ),
              ]),
              renderActions(item, stateLabel),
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
                title: '豆瓣同步历史',
                subtitle: subtitle.value,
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
                  h(
                    NButton,
                    {
                      type: 'primary',
                      loading: syncing.value,
                      onClick: handleSync,
                    },
                    {
                      icon: () =>
                        IconifyIcon
                          ? h(IconifyIcon, {
                              icon: 'lucide:zap',
                              class: 'h-4 w-4',
                            })
                          : null,
                      default: () => '立即同步',
                    },
                  ),
                ],
              },
            ),
            loading.value
              ? h(PluginUI.State, { type: 'loading', title: '加载同步历史' })
              : records.value.length === 0
                ? h(PluginUI.State, {
                    type: 'empty',
                    title: '暂无同步记录',
                    description:
                      '运行豆瓣同步任务后，新增、订阅和下载结果会显示在这里',
                  })
                : h(
                    'div',
                    { class: 'douban-grid' },
                    records.value.map(renderCard),
                  ),
          ],
        });
    },
  };

  return { HistoryPage: DoubanHistoryPage };
}
