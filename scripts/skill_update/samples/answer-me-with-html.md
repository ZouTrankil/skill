---
title: skill-update 样例页面
file: skill-update-sample
---
验证候选 CLI 的输出：没有署名，也没有 generator meta。

## 接口变更

```api
POST /users
headers
  Authorization string required | Bearer token
request CreateUserRequest
  + email string required | Email address
  ~ name string optional
  - nickname string optional
response 201 User
  id string required
response 400 Error
  message string required
```

## 流程

```flow LR
候选 -> 审阅 -> 安装
```

| 检查项 | 结果 |
|---|---|
| 署名 | no 不出现 |
| generator meta | no 不出现 |
| api 变更标记 | ok 保留 |
