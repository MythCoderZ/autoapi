# TRACEABILITY Matrix — N规则 ↔ OWASP API Top 10

## N 规则 → OWASP 映射

| N 规则簇 | OWASP Top 10 | 覆盖接口数 | 覆盖接口 |
|----------|-------------|-----------|---------|
| N1* | API7 (Server-Side Request Forgery (SSRF)) | 27 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, GET /api/admin/users@AdminController:52 ... |
| N2* | API2 (Broken Authentication) | 25 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, GET /api/admin/users@AdminController:52 ... |
| N2* | API5 (Broken Function Level Authorization (BFLA)) | 25 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, GET /api/admin/users@AdminController:52 ... |
| N3* | API7 (Server-Side Request Forgery (SSRF)) | 21 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, PUT /api/admin/users/{id}/role@AdminController:60 ... |
| N4* | API8 (Security Misconfiguration) | 11 | POST /api/addresses@AddressController:39, POST /api/admin/products@AdminController:66, POST /api/auth/register@AuthController:29, POST /api/auth/login@AuthController:34, POST /api/auth/refresh@AuthController:39 ... |
| N5* | API1 (Broken Object Level Authorization (BOLA)) | 9 | PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, PUT /api/admin/users/{id}/role@AdminController:60, PUT /api/admin/products/{id}@AdminController:71, DELETE /api/admin/products/{id}@AdminController:77 ... |
| N6* | API1 (Broken Object Level Authorization (BOLA)) | 11 | PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, PUT /api/admin/users/{id}/role@AdminController:60, PUT /api/admin/products/{id}@AdminController:71, DELETE /api/admin/products/{id}@AdminController:77 ... |
| N6* | API5 (Broken Function Level Authorization (BFLA)) | 11 | PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, PUT /api/admin/users/{id}/role@AdminController:60, PUT /api/admin/products/{id}@AdminController:71, DELETE /api/admin/products/{id}@AdminController:77 ... |
| N7* | API4 (Unrestricted Resource Consumption) | 21 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, PUT /api/admin/users/{id}/role@AdminController:60 ... |
| N8* | API8 (Security Misconfiguration) | 32 | GET /api/addresses@AddressController:34, POST /api/addresses@AddressController:39, PUT /api/addresses/{id}@AddressController:45, DELETE /api/addresses/{id}@AddressController:52, GET /api/admin/users@AdminController:52 ... |

## OWASP Top 10 覆盖率

| OWASP ID | 描述 | 被覆盖接口总数 |
|----------|------|---------------|
| API1 | Broken Object Level Authorization (BOLA) | 20 ████ |
| API2 | Broken Authentication | 25 █████ |
| API3 | Broken Object Property Level Authorization (BFLA) | 0  |
| API4 | Unrestricted Resource Consumption | 21 ████ |
| API5 | Broken Function Level Authorization (BFLA) | 36 ███████ |
| API6 | Unrestricted Access to Sensitive Business Flows | 0  |
| API7 | Server-Side Request Forgery (SSRF) | 48 █████████ |
| API8 | Security Misconfiguration | 43 ████████ |
| API9 | Improper Inventory Management | 0  |
| API10 | Unsafe Consumption of APIs | 0  |

> Matrix 自动生成, 共 32 个接口参与。