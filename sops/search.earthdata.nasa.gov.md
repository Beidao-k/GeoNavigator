# NASA Earthdata Search 操作规范

欢迎来到 NASA Earthdata。该网站交互复杂，存在强制登录、遮罩弹窗及隐藏下载面板，请严格遵循以下准则操作：

## 1. 强制登录与遮罩弹窗处理 (★ 极其重要)
earthdata首页进入时通常有弹窗遮挡log in按钮，需要先关闭弹窗。
* **动作 1（登录）**：下载任何数据前**必须**登录。进入页面后，立即调用 `memory_recall` 查找凭证。通过 `snapshot` 找到 "Earthdata Login" 或 "Login" 按钮，进入并填入凭证提交。
* **动作 2（清理弹窗）**：登录成功后需要点击“Redirect to Application”或重定向url返回主界面，返回后Earthdata 通常会弹出一个**全屏的新手教程遮罩层**（包含 "Start tour" 按钮），这会拦截所有后续点击！
* **操作**：登录后，请立即执行 `snapshot`，寻找名为 "Start tour"、"Close"、"End Tour" 或带有关闭图标（如 `×`）的按钮，调用 `act(ref="...", action_type="click")` 将其关闭。或者也可以尝试调用 `act(ref="...", action_type="press", key="Escape")`。**必须确保遮罩层消失，才能进行下一步搜索！**

## 2. 检索数据集 (Collections)
* **动作**：主界面的搜索框通常没有明显的“搜索”按钮。
* **操作**：调用 `snapshot` 找到搜索输入框（`input_text`），调用 `act(ref="...", action_type="type", text="你的搜索词")`，紧接着调用 `act(ref="...", action_type="press", key="Enter")` 触发搜索。

## 3. 颗粒下载：两段式点击 (★ 核心重难点)
* **动作**：搜索结果出现后，准备下载颗粒（Granules）数据。注意，Earthdata 的真实下载链接是**隐藏在面板里**的。
* **操作**：
  1. **唤醒浮层**：使用 `snapshot` 找到目标颗粒列表中的初步下载图标（如向下箭头 ⬇ 或 `+` 号旁的按钮），调用 `act(ref="该图标的ref", action_type="click")` 来唤醒隐藏的下载面板。**（注意：这里只用 act，不要用 click_download）**
  2. **重新捕获**：执行上一步后，页面会弹出一个包含具体文件名的白色浮层（包含 "Download Files" 选项卡）。**必须立即再次调用 `snapshot`** 重新扫描页面元素。
  3. **触发最终下载**：在新的 snapshot 结果中，找到面板内部**实际的文件名链接**（通常是以 `.h5`, `.hdf`, `.nc` 等结尾的文本），对这个实际文件名使用 `click_download(ref="实际文件名链接的ref")` 正式触发下载。
  4. **防坑注意**：这类下载通常是通过新 Tab 唤起或后台静默触发，执行 `click_download` 后请耐心等待结果返回，只要返回成功即可，不要反复点击。

## 4. 节约 Token 与防空转警告
* **操作**：一旦通过 `snapshot` 锁定了目标输入框或按钮的 `ref`，请直接执行操作。**绝对禁止**在没有改变 DOM 状态的情况下连续调用 `snapshot`。遇到加载状态，优先使用 `wait` 工具。