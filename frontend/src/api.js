import axios from 'axios';

let accessToken = null;

export const setAccessToken = (token) => { accessToken = token || null; };
export const getAccessToken = () => accessToken;
export const isAuthenticated = () => !!accessToken;
export const clearAccessToken = () => { accessToken = null; };

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

const api = axios.create({
    baseURL: API_BASE_URL,
    headers: { 'Content-Type': 'application/json' },
    timeout: 90000,
    withCredentials: true,
});

api.interceptors.request.use(
    (config) => {
        if (accessToken) {
            config.headers.Authorization = `Bearer ${accessToken}`;
        }
        return config;
    },
    (error) => Promise.reject(error)
);

let isRefreshing = false;
let refreshQueue = [];

const flushRefreshQueue = (error, token = null) => {
    refreshQueue.forEach(({ resolve, reject }) => {
        if (error) {
            reject(error);
        } else {
            resolve(token);
        }
    });
    refreshQueue = [];
};

const AUTH_ENDPOINTS = [
    '/api/auth/token/',
    '/api/auth/token/refresh/',
    '/api/auth/register/',
    '/api/auth/google-login/',
];

api.interceptors.response.use(
    (response) => response,
    async (error) => {
        const originalRequest = error.config;
        const requestUrl = originalRequest?.url || '';
        const isAuthCall = AUTH_ENDPOINTS.some((path) => requestUrl.includes(path));

        if (error.response?.status === 401 && originalRequest && !originalRequest._retry && !isAuthCall) {
            if (isRefreshing) {
                return new Promise((resolve, reject) => {
                    refreshQueue.push({
                        resolve: (token) => {
                            originalRequest.headers.Authorization = `Bearer ${token}`;
                            resolve(api(originalRequest));
                        },
                        reject,
                    });
                });
            }

            originalRequest._retry = true;
            isRefreshing = true;

            try {
                const res = await axios.post(
                    `${API_BASE_URL}/api/auth/token/refresh/`,
                    {},
                    { withCredentials: true, timeout: 90000 }
                );

                const newToken = res.data?.access;
                if (newToken) {
                    setAccessToken(newToken);
                    flushRefreshQueue(null, newToken);
                    originalRequest.headers.Authorization = `Bearer ${newToken}`;
                    return api(originalRequest);
                }
                throw new Error('No access token returned on refresh');
            } catch (refreshError) {
                flushRefreshQueue(refreshError);
                clearAccessToken();
                window.dispatchEvent(new CustomEvent('ingrexa:session-expired'));
                return Promise.reject(refreshError);
            } finally {
                isRefreshing = false;
            }
        }

        return Promise.reject(error);
    }
);

export default api;
