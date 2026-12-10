# 前端扫描正则模式（可选辅助输入）

当用户同时提供前端项目源码时，detector 可使用下列正则扫描前端代码，从调用侧反向验证后端接口签名，填补 Java 注解扫描的盲区（如运行时动态拼 path）。

## 1. axios 调用模式

```
// 精确 path 匹配
axios\.(get|post|put|delete|patch)\(\s*['"](/[^'"]+)['"]

// 带变量的 path 拼接
axios\.(get|post|put|delete|patch)\(\s*`/([^`]+)\$\{([^}]+)\}([^`]*)`

// axios.create 实例
const\s+\w+\s*=\s*axios\.create\(\{\s*baseURL:\s*['"]([^'"]+)['"]\s*\}\)
\w+\.(get|post|put|delete|patch)\(\s*['"](/[^'"]+)['"]
```

## 2. fetch 原生调用

```
fetch\(\s*['"](/[^'"]+)['"]\s*,?\s*\{?\s*method:\s*['"](GET|POST|PUT|DELETE|PATCH)['"]
```

## 3. apiClient / request 封装

```
// 常见封装命名
apiClient\.(get|post|put|delete|patch)\(\s*['"](/[^'"]+)['"]
request\(\s*\{[^}]*url:\s*['"](/[^'"]+)['"][^}]*method:\s*['"](GET|POST|PUT|DELETE|PATCH)['"]
request\(\s*['"](/[^'"]+)['"]\s*,\s*\{[^}]*method:\s*['"](GET|POST|PUT|DELETE|PATCH)['"]
```

## 4. React Query / Vue Query

```
useQuery\(\s*\[\s*['"]([^'"]+)['"]\s*\]
useMutation\([^)]*\)\.mutate\(\s*\w+\s*=>\s*\w+\.(get|post|put|delete|patch)\(
```

## 5. gRPC / tRPC（非 REST，扫描后标记为特殊）

```
// 识别 proto 文件
\.proto$\s*rpc\s+(\w+)\s*\(\s*(\w+)\s*\)\s*returns\s*\(\s*(\w+)\s*\)
```

## 6. 交叉验证规则

前端扫描结果与 Java 后端扫描结果做如下交叉：

| 场景 | 处理 |
|---|---|
| 前端有调用，后端找不到 Controller 映射 | 标记为 **可疑 path** → 加入 `doubtful_points` |
| 后端有接口，前端全部扫描后未发现任何调用 | 标记为 **后端死代码**（可能被其他前端/移动端使用） |
| 前端 method 与后端映射冲突 | 以后端为准，但在 doubts 中上报 |
| 前端 path 含变量且后端为 `{param}` 占位 | 归一化后匹配成功，填充 path_params |

## 7. 文件扩展名

前端扫描默认覆盖：`.js .jsx .ts .tsx .vue .js .jsx .ts .tsx .vue .svelte`

**不扫描**：`node_modules/`、`dist/`、`.next/`、`build/`、`.nuxt/`