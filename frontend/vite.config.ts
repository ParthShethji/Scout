import {defineConfig, loadEnv} from 'vite';
export default defineConfig(({mode})=>({server:{proxy:{'/api':loadEnv(mode,'.','').BASKET_API_PROXY||'http://127.0.0.1:8000'}}}));
