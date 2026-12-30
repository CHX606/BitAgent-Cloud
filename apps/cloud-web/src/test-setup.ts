import { cleanup, configure } from '@testing-library/react';

// 整套测试并行跑时机器很忙，默认等 1 秒会偶发失败
configure({ asyncUtilTimeout: 5000 });

beforeEach(() => localStorage.clear());

// 等还在路上的假请求回来再收场，不然它们会在页面环境拆掉之后更新界面，整套测试偶发报错
afterAll(async () => {
  cleanup();
  await new Promise((done) => setTimeout(done, 100));
});
