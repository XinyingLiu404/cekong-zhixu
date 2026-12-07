# 测控智序 SatScheduler · 公网部署包

这个文件夹就是**可以直接上传到 GitHub、然后用 Streamlit Community Cloud 一键部署**的最小集合。
只要这个文件夹里的文件，别人就能在浏览器里打开你的系统，**不需要装 Python、不需要你的电脑开着**。

---

## 一、里面有什么

| 文件 | 作用 | 能否删 |
|---|---|---|
| `app.py` | 主程序（Streamlit 界面） | ❌ 必须 |
| `satellite_config.py` | 配置（地面站坐标、天线、任务类型等） | ❌ 必须 |
| `satellite_service.py` | TLE 获取 / 过境计算 / 冲突检测 | ❌ 必须 |
| `scheduler.py` | 排班引擎 | ❌ 必须 |
| `prep.py` | 作业准备清单引擎 | ❌ 必须 |
| `TLE.csv` | 关注清单（5 颗云遥宇航卫星） | ⭕ 可删，删了就跑全量 |
| `requirements.txt` | 依赖清单，云端靠它自动装库 | ❌ 必须 |
| `.streamlit/config.toml` | 主题与服务器设置 | ⭕ 可删，会回落默认样式 |
| `README.md` | 就是本文件 | ⭕ 可删 |

> ⚠️ 上传时**注意 `.streamlit` 这个文件夹是隐藏目录**，GitHub 网页拖拽上传时容易漏掉。
> 漏了不影响运行，只是配色会变回默认。想保留就手动建：`Add file → Create new file`，路径填 `.streamlit/config.toml`。

---

## 二、部署步骤（全程网页操作，不用命令行）

### 第 1 步：注册 GitHub（约 3 分钟）

1. 打开 https://github.com/signup
2. 用邮箱注册，用户名建议用英文（如 `liuxinying`）
3. 验证邮箱

### 第 2 步：新建仓库

1. 右上角 `+` → **New repository**
2. Repository name：`sat-scheduler`（随便起，英文）
3. 选 **Public**（⚠️ Streamlit 免费版只能部署公开仓库）
4. **不要**勾选 "Add a README file"
5. 点 **Create repository**

### 第 3 步：上传文件

1. 在新仓库页面点 **uploading an existing file**（或 `Add file → Upload files`）
2. 把**这个文件夹里的文件**全部拖进去（`app.py`、四个 `.py`、`TLE.csv`、`requirements.txt`、`README.md`）
3. 底部点 **Commit changes**

### 第 4 步：创建 Streamlit 应用

1. 打开 https://share.streamlit.io
2. 点 **Continue with GitHub** 授权登录
3. 点 **Create app** / **New app**
4. 填写：
   - Repository：`你的用户名/sat-scheduler`
   - Branch：`main`
   - Main file path：`app.py`
5. 点 **Deploy**

### 第 5 步：等 3–6 分钟

部署成功后，你会拿到一个网址，长这样：

```
https://sat-scheduler-xxxxxx.streamlit.app
```

**把这个链接发给任何人，他打开浏览器就能用。** 不需要装任何东西，也不需要你的电脑开着。

---

## 三、部署后必须知道的 4 件事

1. **免费实例会休眠**：约 12 小时无人访问会自动睡眠。别人第一次点开时会出现 "Wake up" 按钮，点一下等 30 秒左右即可。这是免费的代价，不是 bug。
2. **资源有限**：1 GB 内存。这个应用足够用，但不要同时开很多页面。
3. **数据不持久**：云端磁盘是临时的，`tle_cache.txt` 重启会丢，属正常。
4. **代码是公开的**：Public 仓库任何人可见。如果以后要参赛保密，需要改用私有仓库（Streamlit 付费版）或别的部署方式。

---

## 四、改完代码怎么更新

在 GitHub 网页上直接编辑对应文件 → Commit，Streamlit Cloud 会**自动重新部署**，不用重新创建应用。

---

## 五、本地运行（调试用）

```bash
pip install -r requirements.txt
streamlit run app.py
```

浏览器打开 http://localhost:8501

---

## 六、断网也能演示

`satellite_config.py` 里内置了兜底 TLE 根数，`DEMO_MODE = True` 会注入路演冲突场景。
即使 CelesTrak 连不上，过境预报和排班演示依然能跑通——**路演现场没网也不怕**。

---

## 七、敏感信息处理（重要）

本仓库**不含真实站点参数**。`satellite_config.py` 里只有演示占位值：

```
站点名称：示例地面站（演示）
坐标：40.0°N, 116.0°E
海拔：50 m
```

真实值通过环境变量注入，**永远不写进代码**：

| 变量 | 含义 |
|---|---|
| `GS_NAME` | 站点名称 |
| `GS_LAT` | 纬度 |
| `GS_LON` | 经度 |
| `GS_ELEV_M` | 海拔（米） |

- **本地运行**：在启动前设置系统环境变量，或写成 `set GS_NAME=xxx` 再启动
- **Streamlit Cloud**：`App → Settings → Secrets`，按 TOML 格式填

> ⚠️ 提醒：Public 仓库等于**源码完全公开**。任何写死在 `.py` 里的内容（密码、密钥、
> 真实坐标、内部编号）都会被人看到。要用私密数据，只能走环境变量 / Secrets。
