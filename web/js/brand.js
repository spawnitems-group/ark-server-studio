// Single source of truth for product naming/branding (BRANDING.md). Rename the product here only.
export const APP_NAME = 'ARK Server Studio';
export const FULL_NAME = 'SpawnItems ARK Server Studio';
export const APP_SHORT = 'ARK Server Studio';
export const BRAND = 'SpawnItems';
export const AUTHOR = 'Patrik Mozejko';
export const COPYRIGHT = '© 2026 Patrik Mozejko';
export const LICENSE = 'MIT License';
export const KOFI_URL = 'https://ko-fi.com/spawnitems';
export const SITE_URL = 'https://spawnitems-group.gitlab.io';
export const GROUP_URL = 'https://gitlab.com/spawnitems-group';
export const REPO_URL = 'https://gitlab.com/spawnitems-group/arkserver-studio';
export const RELEASES_URL = REPO_URL + '/-/releases';
export const HELP_URL = REPO_URL + '#readme';
export const LOGO = {s32: 'assets/brand/spawnitems_32.png', s48: 'assets/brand/spawnitems_48.png', s256: 'assets/brand/spawnitems_256.png'};
export const DAMAGE_SETTING_ID = 'GameUserSettings.ini|ServerSettings|ShowFloatingDamageText';

/** Open an external link in the system browser (POST /api/open-url), falling back to a new tab. */
export async function openExternal(url, api) {
  try {
    if (api) { await api.post('/api/open-url', {url}); return true; }
  } catch (e) { /* endpoint missing or refused → fall back */ }
  const w = window.open(url, '_blank', 'noopener,noreferrer');
  return !!w;
}
export default {APP_NAME, BRAND, AUTHOR, COPYRIGHT, LICENSE, KOFI_URL, SITE_URL, REPO_URL, RELEASES_URL, HELP_URL, LOGO, DAMAGE_SETTING_ID, openExternal};
