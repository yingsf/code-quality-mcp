# Java 中文注释与 Javadoc 规范

## 1. 总体原则与稳定语义约束

- 采用本规范的项目使用**简体中文**编写 Javadoc 与代码注释；类名、方法名、参数名、注解名、协议名、配置键与技术术语保留英文。
- **只对已编写的 Javadoc 与注释执行结构与语义把关**：不强制为每个私有方法或自明 getter/setter 补写形式化 Javadoc，优先保证对外契约、关键业务规则、并发/事务约束与非直觉实现的说明清晰准确。
- **代码签名与类型系统是权威类型来源**：Javadoc 不机械复述参数类型或方法名，重点说明职责、取值边界、空值语义、不变量、异常条件、事务与并发副作用。
- 使用客观、明确、工程化的书面语气，禁止出现“我觉得”“先这样”“临时改一下”等口语化表达。

### 稳定语义红线（严禁记录开发历史与无主临时待办）

Javadoc 与普通注释只描述代码**当前稳定的行为、契约与长期外部约束**，必须能脱离当前对话、需求单、PR、Commit 和迭代编号独立成立。

**严禁出现以下内容**：

- 需求编号、开发阶段、迭代代号、评审意见或对话上下文；
- “新增”“修改”“重构”“优化”“兼容旧逻辑调整”等过程动作描述；
- 新旧实现对比、Bug 现象经过或修复历史；
- 裸 `TODO`、空 `TODO()` 以及任何 `FIXME`、`HACK` 临时标记；
- 成片注释掉的废弃代码（由 Git 历史留存）。

> 允许保留带明确归属人的 `TODO(owner)`（格式 `\bTODO\([A-Za-z0-9_.\-@]+\)`，如 `// TODO(alice) 下游接口切流后下线兼容分支`），便于跨团队跟踪清理责任人。

修改代码时，必须同步核对变更处及相邻既有注释，删除过时说明，确保注释与实际行为完全一致。

---

## 2. Javadoc 基本格式与 Java 标准边界

- Javadoc 必须使用 `/** ... */` 块注释，**禁止使用 `/*** ... ***/` 装饰分隔墙**。
- **首句摘要铁律（`javadoc:J001`）**：
  1. 遵循 Java Javadoc 传统，首句摘要必须非空，且以中文句号（`。`）或英文句点（`.`）结尾；
  2. 覆写父接口/父类且直接复用父类契约时，显式允许使用 `/** {@inheritDoc} */`；
  3. 团队简洁单行写法（如 `/** 查询用户详情。 @author alice */`）可被静态规则 `J001` 放行，但需知悉 **JDK 标准 `javadoc` 工具仅将行首 `@tag` 识别为块标签**；若需生成标准 HTML Javadoc 文档，请使用多行格式并将 `@author` 置于独立行首。
- **多行结构与标签顺序（`javadoc:J002`）**：
  1. 多行 Javadoc 中，正文描述与首个行首块标签之间必须保留一个空 `*` 行；
  2. 核心契约标签必须遵循 `@param` → `@return` → `@throws` / `@exception` 顺序；
  3. 元数据与参考标签（`@author`、`@since`、`@version`、`@see`、`@deprecated`）允许置于块尾。

标准多行 Javadoc 示例：

```java
/**
 * 按租户与订单编号查询有效订单详情。
 *
 * <p>仅返回未逻辑删除的订单记录；并发读取无状态副作用。
 *
 * @param tenantId 租户唯一标识，不能为空
 * @param orderNo 业务订单号，长度不超过 64 字符
 * @return 匹配的订单对象；记录不存在时返回 {@code null}
 * @throws IllegalArgumentException 当租户标识或订单号为空白时抛出
 */
public OrderDetail findOrder(String tenantId, String orderNo) {
    ...
}
```

---

## 3. 空壳标签、签名一致性与返回值约束

- **禁止空壳与未替换模板（`javadoc:J003`）**：
  - 禁止纯空白 `/** */`；
  - 禁止无说明文本的 `@param`、`@return`、`@throws`/`@exception`、`@author`；
  - 禁止残留 IDE 自动生成但未替换的 `${USER}`、`${DATE}`、`${YEAR}` 等模板占位符。
- **参数签名严格一致（`javadoc:J004`）**：
  - `@param name` 必须与方法、构造器或 `record` 组件（含紧凑构造器继承的组件名）真实形参一致，不得出现已删除的旧参数名或重复声明；
  - 泛型类、接口、`record` 或泛型方法的类型参数使用 `@param <T> 说明`，并须与真实类型参数声明一致；
  - Java 8+ 显式接收者参数（如 `Foo this`）不计入 `@param`。
- **无返回值契约（`javadoc:J005`）**：
  - `void` 方法、构造器及 `record` 紧凑构造器禁止声明 `@return` 标签；
  - 非 `void` 方法不强迫补写 `@return`，但一旦编写必须说明返回值含义（及可否为 `null`）。

---

## 4. 特殊语法与常见框架约定

- **SpringDoc / Swagger 注解共存**：若 Controller 接口或 DTO 字段已使用 `@Operation`、`@Schema` 等注解完整表达对外 API 文档，无需在 Javadoc 中逐字重复抄写全部字段；Javadoc 聚焦内部调用约定、鉴权前提、事务或幂等约束即可。
- **Lombok 生成代码**：使用 `@Data`、`@Builder`、`@RequiredArgsConstructor`、`@Slf4j` 时，在类或关键字段上说明模型职责与不变式，不为自动生成的常规 getter/setter 额外堆砌废话注释。
- **`@Override` 方法**：语义与父接口完全一致时可省略 Javadoc 或使用 `{@inheritDoc}`；仅当子类收窄前置条件、新增异常或引入并发/事务副作用时补充说明。
- **枚举与状态机**：枚举类应简述整体状态语义，对非自明枚举常量或有状态流转约束的值补充简短 Javadoc。
- **有状态类与 Spring Bean**：持有可变状态、缓存、锁、线程池或 `ThreadLocal` 的类，应在类 Javadoc 中明确并发安全假设、生命周期与资源释放责任。

---

## 5. 静态检查抑制注释规范（`javadoc:J007`）

未获明确授权不得擅自添加检查抑制注释。确因外部框架或历史协议约束必须局部抑制时：

1. **严禁宽泛抑制**：禁止使用 `@SuppressWarnings("all")`（含数组写法）；
2. **必须附带客观原因**：
   - `@SuppressWarnings("unchecked")` 等精确抑制必须在**同行或前一行**附带非空行注释或块注释说明具体原因（方法自身的 Javadoc 不算作抑制原因）；
   - `// NOSONAR` 必须在**同行尾部**写明具体原因（禁止裸 `// NOSONAR`）。
3. **语义把关边界**：静态引擎 `javadoc:J007` 负责核验原因注释存在性，原因本身是否客观充分由架构评审与注释复核的人工/智能体语义检查把关。

```java
// 反例：宽泛抑制或无原因抑制
@SuppressWarnings("all")
public void legacyCall() { ... }

int x = compute(); // NOSONAR

// 正例：精确规则 + 客观原因说明
// 第三方反序列化接口返回原始 Map，此处已通过 schema 校验确保键值类型安全
@SuppressWarnings("unchecked")
public Map<String, Object> parsePayload(Object raw) { ... }

String secretHeader = "X-Custom-Auth"; // NOSONAR 仅声明 HTTP 请求头名称常量，非真实凭据
```

---

## 6. 内置硬规则速查（`javadoc:J001~J007`）

| 规则编号 | 默认级别 | 类别 | 检查内容 |
| :--- | :--- | :--- | :--- |
| `javadoc:J001` | `MINOR` | `documentation` | 首句摘要非空且以 `。` 或 `.` 结尾；豁免 `{@inheritDoc}`；兼容单行 `/** 摘要。 @author xxx */` |
| `javadoc:J002` | `MINOR` | `documentation` | 多行 Javadoc 正文与块标签间须有空 `*` 行；核心标签遵循 `@param` → `@return` → `@throws`/`@exception` |
| `javadoc:J003` | `MAJOR` | `documentation` | 禁止纯空白 `/** */`、空壳块标签与未替换 IDE 模板占位符（`${USER}`/`${DATE}`/`${YEAR}`） |
| `javadoc:J004` | `MAJOR` | `documentation` | `@param`（含泛型 `<T>` 与 `record` 紧凑构造器组件）须与真实签名一致且无重复 |
| `javadoc:J005` | `MINOR` | `documentation` | `void` 方法、构造器及紧凑构造器禁止声明 `@return` |
| `javadoc:J006` | `MINOR` | `documentation` | 允许带归属人的 `TODO(owner)`，禁止裸 `TODO`、空 `TODO()` 与任何 `FIXME`/`HACK` |
| `javadoc:J007` | `MAJOR` | `configuration` | 禁止 `@SuppressWarnings("all")`、同行/前一行无注释的 `@SuppressWarnings(...)` 与裸 `// NOSONAR` |
