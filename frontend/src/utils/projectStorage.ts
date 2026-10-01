import { profileStorageKey } from '../runtime/profileStorage';
import { getProfileContext } from '../runtime/profileContext';

const PROFILE_ID = getProfileContext().profileId;

export function getBrowserStorage(): Storage | null {
  return typeof window === 'undefined' ? null : window.localStorage;
}

export function loadProjectIds(logicalKey: string): string[] {
  try {
    const raw = window.localStorage.getItem(profileStorageKey(PROFILE_ID, logicalKey));
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string') : [];
  } catch {
    return [];
  }
}

export function saveProjectIds(logicalKey: string, ids: string[]) {
  window.localStorage.setItem(profileStorageKey(PROFILE_ID, logicalKey), JSON.stringify(ids));
}
