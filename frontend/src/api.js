import axios from 'axios';
import { Capacitor } from '@capacitor/core';

export const DEFAULT_CLOUD_BACKEND = 'https://audio-converter-7v1g.onrender.com';

export const getBaseUrl = () => {
  const customUrl = localStorage.getItem('audio_converter_api_url');
  if (customUrl && customUrl.trim()) {
    const trimmed = customUrl.trim().replace(/\/+$/, '');
    return trimmed.endsWith('/api') ? trimmed : `${trimmed}/api`;
  }
  const envUrl = import.meta.env.VITE_API_BASE_URL;
  if (envUrl && envUrl.trim()) {
    const trimmed = envUrl.trim().replace(/\/+$/, '');
    return trimmed.endsWith('/api') ? trimmed : `${trimmed}/api`;
  }
  // Mobile APK (Capacitor) or GitHub Pages live deployment -> use cloud backend
  if (Capacitor.isNativePlatform()) {
    return `${DEFAULT_CLOUD_BACKEND}/api`;
  }
  if (typeof window !== 'undefined' && window.location && (window.location.hostname.includes('github.io') || (window.location.hostname !== 'localhost' && window.location.hostname !== '127.0.0.1'))) {
    return `${DEFAULT_CLOUD_BACKEND}/api`;
  }
  return '/api';
};

export const setCustomServerUrl = (url) => {
  if (!url || !url.trim()) {
    localStorage.removeItem('audio_converter_api_url');
  } else {
    let clean = url.trim().replace(/\/+$/, '');
    if (!clean.startsWith('http://') && !clean.startsWith('https://')) {
      clean = 'http://' + clean;
    }
    localStorage.setItem('audio_converter_api_url', clean);
  }
};

export const getSavedServerUrl = () => {
  return localStorage.getItem('audio_converter_api_url') || '';
};

export const isLocalBackendUrl = (url = null) => {
  const target = (url !== null && url !== undefined ? url : getBaseUrl() || '').trim();
  if (!target) return false;
  if (target.startsWith('/')) {
    if (typeof window === 'undefined' || !window.location) return false;
    const host = (window.location.hostname || '').toLowerCase();
    return host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
  }
  try {
    const parsed = new URL(target);
    const host = (parsed.hostname || '').toLowerCase();
    if (host === 'localhost' || host === '127.0.0.1' || host === '[::1]' || host === '10.0.2.2') {
      return true;
    }
    if (/^192\.168\.\d{1,3}\.\d{1,3}$/.test(host)) return true;
    if (/^10\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host)) return true;
    if (/^172\.(1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}$/.test(host)) return true;
    return false;
  } catch {
    return false;
  }
};

export const fetchServerCapabilities = async () => {
  const local = isLocalBackendUrl();
  const baseUrl = getBaseUrl();
  try {
    const res = await axios.get(`${baseUrl}/health`, { timeout: 5000 });
    const data = res.data || {};
    const serverFlag = typeof data.youtube_enabled === 'boolean' ? data.youtube_enabled : local;
    return {
      online: true,
      isLocal: local,
      youtubeEnabled: local ? serverFlag : data.youtube_enabled === true,
    };
  } catch {
    return {
      online: false,
      isLocal: local,
      youtubeEnabled: false,
    };
  }
};

export const testServerConnection = async (url) => {
  const raw = (url && url.trim()) ? url.trim().replace(/\/+$/, '') : getBaseUrl().replace(/\/api$/, '');
  const cleanTarget = raw.endsWith('/api') ? raw.replace(/\/api$/, '') : raw;
  
  // Try 1: /api/health
  try {
    const res = await axios.get(`${cleanTarget}/api/health`, { timeout: 8000 });
    return { ok: true, data: res.data };
  } catch (err1) {
    // Try 2: /health
    try {
      const res = await axios.get(`${cleanTarget}/health`, { timeout: 8000 });
      return { ok: true, data: res.data };
    } catch (err2) {
      // Try 3: / or /docs
      try {
        const res = await axios.get(`${cleanTarget}/docs`, { timeout: 8000 });
        return { ok: true, data: 'Connected' };
      } catch {
        throw new Error(err1.response?.data?.detail || err1.message || 'Could not connect to server');
      }
    }
  }
};

const api = axios.create({
  timeout: 45000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Interceptor to always use current base URL
api.interceptors.request.use((config) => {
  config.baseURL = getBaseUrl();
  return config;
});

export const convertMedia = async (url, bitrate = '192k', platform = 'auto', audioOnly = false) => {
  try {
    const response = await api.post('/reel/convert', { 
      url, 
      bitrate, 
      platform,
      audio_only: Boolean(audioOnly)
    });
    return response.data;
  } catch (error) {
    if (error.response && error.response.data && error.response.data.error) {
      throw new Error(error.response.data.error);
    }
    throw new Error(error.message || 'Unable to connect to converter service.');
  }
};

export const convertReel = async (url, bitrate = '192k', platform = 'instagram', audioOnly = false) => {
  return convertMedia(url, bitrate, platform, audioOnly);
};

export const getJobStatus = async (jobId) => {
  try {
    const response = await api.get(`/reel/status/${jobId}`);
    return response.data;
  } catch (error) {
    if (error.response && error.response.data && error.response.data.error) {
      throw new Error(error.response.data.error);
    }
    throw new Error(error.message || 'Error checking conversion status.');
  }
};

export const getDownloadUrl = (jobId) => {
  return `${getBaseUrl()}/reel/download/${jobId}`;
};

export const getVideoDownloadUrl = (jobId) => {
  return `${getBaseUrl()}/reel/download-video/${jobId}`;
};

export const getFullscreenVideoDownloadUrl = (jobId) => {
  return `${getBaseUrl()}/reel/download-video-fullscreen/${jobId}`;
};

export const getItemDownloadUrl = (jobId, itemIndex, inline = false) => {
  const query = inline ? '?inline=true' : '';
  return `${getBaseUrl()}/reel/download-item/${jobId}/${itemIndex}${query}`;
};

export const getZipDownloadUrl = (jobId) => {
  return `${getBaseUrl()}/reel/download-zip/${jobId}`;
};

export default api;
