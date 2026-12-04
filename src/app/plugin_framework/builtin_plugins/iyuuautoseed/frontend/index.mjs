/** IYUU 自动辅种插件前端：站点凭证绑定。 */

export default function (host) {
  const { h, ref, reactive, onMounted } = host.Vue;
  const { NButton, NInput } = host.NaiveUI;
  const { IconifyIcon, PageHeader, PluginUI } = host;
  const rc = host.api;

  const API_BASE = '/plugin-framework/plugins/iyuuautoseed/api';

  const BindSitesPage = {
    name: 'BindSitesPage',
    setup() {
      const loading = ref(false);
      const sites = ref([]);
      const errorMsg = ref('');
      const forms = reactive({});
      const results = reactive({});
      const binding = ref('');

      async function fetchData() {
        loading.value = true;
        errorMsg.value = '';
        try {
          sites.value =
            (await rc.get(`${API_BASE}/bindable_sites`)) || [];
          for (const site of sites.value) {
            if (!forms[site.site]) {
              forms[site.site] = {
                passkey: site.api_key || '',
                uid: site.bound_uid || '',
              };
            }
          }
        } catch (error) {
          console.error('[IYUUAutoSeed]', error);
          errorMsg.value = error?.message || '获取站点列表失败';
          sites.value = [];
        } finally {
          loading.value = false;
        }
      }

      onMounted(fetchData);

      function credentialLabel(row) {
        return row.auth_type === 'api_key' ? 'API Key' : 'Passkey';
      }

      async function bind(row) {
        const form = forms[row.site] || {};
        if (!form.passkey || !form.uid) {
          results[row.site] = {
            ok: false,
            msg: `请填写 ${credentialLabel(row)} 和 UID`,
          };
          return;
        }
        binding.value = row.site;
        try {
          await rc.post(`${API_BASE}/bind_site`, {
            site: row.site,
            passkey: form.passkey,
            uid: form.uid,
          });
          results[row.site] = { ok: true, msg: '绑定成功' };
        } catch (error) {
          results[row.site] = {
            ok: false,
            msg: error?.message || '绑定失败',
          };
        } finally {
          binding.value = '';
        }
      }

      function badge(text, tone) {
        return h(PluginUI.Badge, { tone }, { default: () => text });
      }

      function renderSite(row) {
        const form = forms[row.site] || {};
        const result = results[row.site];
        const isBinding = binding.value === row.site;
        return h(
          PluginUI.Card,
          { key: row.site },
          {
            default: () => [
              h('div', { class: 'plugin-card__header' }, [
                h('span', { class: 'plugin-card__icon' }, [
                  h(IconifyIcon, { icon: 'lucide:globe', class: 'h-5 w-5' }),
                ]),
                h('div', { class: 'plugin-card__body' }, [
                  h(
                    'div',
                    { class: 'plugin-card__title' },
                    row.nickname || row.site,
                  ),
                  h('div', { class: 'plugin-card__meta' }, row.site),
                ]),
                h('div', { class: 'plugin-actions' }, [
                  row.local ? badge('本地已配置', 'primary') : null,
                  row.bound
                    ? badge(
                        `已绑定${row.bound_time ? ` · ${row.bound_time.slice(0, 10)}` : ''}`,
                        'success',
                      )
                    : null,
                ]),
              ]),
              h('div', { class: 'plugin-inline-form' }, [
                h(NInput, {
                  size: 'small',
                  type: row.auth_type === 'api_key' ? 'text' : 'password',
                  showPasswordOn: 'click',
                  placeholder: credentialLabel(row),
                  value: form.passkey || '',
                  'onUpdate:value': (value) => {
                    form.passkey = value;
                  },
                }),
                h(NInput, {
                  size: 'small',
                  placeholder: 'UID',
                  value: form.uid || '',
                  'onUpdate:value': (value) => {
                    form.uid = value;
                  },
                }),
              ]),
              h('div', { class: 'plugin-card__footer' }, [
                result
                  ? badge(result.msg, result.ok ? 'success' : 'danger')
                  : h('span', { class: 'plugin-subtext' }, '凭证仅保存在本地'),
                h(
                  NButton,
                  {
                    size: 'small',
                    type: 'primary',
                    loading: isBinding,
                    onClick: () => bind(row),
                  },
                  {
                    icon: () =>
                      IconifyIcon
                        ? h(IconifyIcon, {
                            icon: 'lucide:link',
                            class: 'h-4 w-4',
                          })
                        : null,
                    default: () => (isBinding ? '绑定中' : '绑定'),
                  },
                ),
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
                title: '绑定站点',
                subtitle:
                  '将站点凭证绑定到 IYUU 账号，可提高鉴权站点的辅种匹配质量',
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
              ? h(PluginUI.State, { type: 'loading', title: '加载可绑定站点' })
              : errorMsg.value
                ? h(PluginUI.State, {
                    type: 'error',
                    title: '站点列表加载失败',
                    description: errorMsg.value,
                    onRetry: fetchData,
                  })
                : sites.value.length === 0
                  ? h(PluginUI.State, {
                      type: 'empty',
                      title: '暂无可绑定站点',
                      description: '请先在插件配置中填写 IYUU Token',
                    })
                  : h(
                      'div',
                      { class: 'plugin-list' },
                      sites.value.map(renderSite),
                    ),
          ],
        });
    },
  };

  return { BindSitesPage };
}
