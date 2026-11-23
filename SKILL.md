---
name: "obsidian-summarize"
description: "Summarizes conversation into structured Markdown and saves to Obsidian Vault. Invoke when user asks to save conversation summary, create Obsidian note from dialogue, or export AI interaction to vault."
---

# Obsidian Summarize

This skill automatically summarizes conversations into structured Markdown notes and saves them to the Obsidian Vault directory.

## When to Use

**CRITICAL: Invoke this skill IMMEDIATELY when:**
- User asks to save/export conversation summary to Obsidian
- User wants to create an Obsidian note from the current dialogue
- User mentions "保存笔记", "整理对话", "总结到 Obsidian"
- User wants to archive AI interaction results

## Configuration

### Vault Path
Default Obsidian Vault directory: `/Users/zhangxc/obsidian_docs/01-Notes/AI对话整理/`

### File Naming Convention
```
{序号}-{中文标题}.md
```

Example: `06-IIMS-Docker容器化部署计划.md`

### Frontmatter Template
Every note MUST include:
```yaml
---
title: "{对话主题}"
date: {YYYY-MM-DD}
tags: [{标签1}, {标签2}, {标签3}]
source: AI助手对话整理
status: {进行中/已完成/已归档}
---
```

## Workflow

### Step 1: Analyze Conversation
1. Identify the core topic/theme of the conversation
2. Extract key decisions, code snippets, and outcomes
3. Determine appropriate tags (2-5 relevant labels)
4. Assess completion status (进行中/已完成/已归档)

### Step 2: Generate Structured Note
Create a Markdown document with:
- **Title**: Clear, descriptive Chinese title
- **Background**: Project context and goals
- **Key Decisions**: Important choices made (with reasoning)
- **Completed Steps**: What has been accomplished
- **Pending Steps**: What remains to be done
- **Technical Details**: Code snippets, configurations, commands
- **References**: Links to related files or documentation
- **Metadata**: Creation time, conversation rounds, status

### Step 3: Save to Obsidian Vault
1. Generate filename following naming convention
2. Write Markdown file to vault directory
3. Verify file was created successfully

### Step 4: Update Index (Optional)
If an index file exists, add a link to the new note:
```markdown
- [[{文件名}]] —— {简短描述}
```

## Output Format

### Markdown Structure
```markdown
---
title: {对话主题}
date: {YYYY-MM-DD}
tags: [{标签1}, {标签2}]
source: AI助手对话整理
status: {状态}
---

# {对话主题}

> {一句话总结对话内容}

## 📋 项目背景
{背景信息}

## 🎯 核心决策
{关键决策点}

## ✅ 已完成步骤
{完成的步骤}

## 📝 待完成步骤
{待办事项}

## 🔧 关键技术点
{技术细节、代码示例}

## 📚 参考文档
{相关链接}

## 📅 元数据
- **创建时间**: {YYYY-MM-DD}
- **对话轮次**: {N} 轮
- **核心主题**: {主题}
- **当前状态**: {状态}
```

## Error Handling

### Vault Directory Not Found
- Check if `/Users/zhangxc/obsidian_docs` exists
- If not, ask user for correct vault path
- Do NOT create the directory automatically

### File Write Failed
- Verify write permissions
- Check if file is already open in Obsidian (may cause lock)
- Suggest manual copy as fallback

### Conversation Too Long
- If conversation exceeds 100 lines, focus on:
  - Key decisions and outcomes
  - Code snippets and configurations
  - Pending action items
- Omit verbose exploration steps

## Examples

### Example 1: Technical Discussion
**Input**: User and AI discussed Docker deployment for IIMS project

**Output File**: `06-IIMS-Docker容器化部署计划.md`

```yaml
---
title: IIMS Docker 容器化部署计划
date: 2026-09-23
tags: [Docker, IIMS, 容器化, 部署]
source: AI助手对话整理
status: 进行中
---

# IIMS Docker 容器化部署计划

> 本次 AI 对话围绕「IIMS 服务器版本容器化部署」展开。

## 📋 项目背景
...
```

### Example 2: Code Review Summary
**Input**: User asked for code review of authentication module

**Output File**: `07-认证模块代码审查总结.md`

```yaml
---
title: 认证模块代码审查总结
date: 2026-09-24
tags: [代码审查, 认证, Python]
source: AI助手对话整理
status: 已完成
---

# 认证模块代码审查总结

> 本次对话完成了认证模块的代码审查，发现 3 个改进点。

## ✅ 审查结果
...
```

## Best Practices

1. **Keep it concise**: Focus on outcomes, not exploration steps
2. **Use emojis**: Visual markers (📋, 🎯, ✅, 📝, 🔧, 📚, 📅) improve readability
3. **Include code blocks**: Always preserve important code snippets
4. **Add metadata**: Date, tags, and status help with future search
5. **Link related notes**: Use Obsidian double-bracket syntax `[[文件名]]`
6. **Update index**: Maintain the index page for navigation

## Integration with Obsidian CLI

If `obsidian` CLI is installed, you can also:
- Search existing notes: `obsidian search query="{主题}" limit=5`
- Read existing notes: `obsidian read file="{文件名}"`
- Update index: `obsidian append file="00-索引页.md" content="- [[{新笔记}]]"`

Install CLI with:
```bash
npm install -g obsidian-cli
# or
pip install obsidian-cli --break-system-packages
```

## Notes

- This skill creates **reusable** notes, not one-off outputs
- Avoid including sensitive data (passwords, tokens, internal URLs)
- Use generic placeholders when sharing skill examples
- Always respect Obsidian's file locking (don't write if vault is locked)
