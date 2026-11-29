package toolslogic

import (
	"fmt"
	"strings"
)

// Spec mirrors models.ToolSpec (a frozen data holder — no __post_init__
// validation in Python). InputSchema/OutputSchema/Permissions/Legacy use the
// JSON shapes; TimeoutMs holds {"default", "maximum"} milliseconds.
type Spec struct {
	Name         string
	Version      string
	Owner        string
	Description  string
	InputSchema  map[string]any
	OutputSchema map[string]any
	Risk         string
	Idempotency  string
	TimeoutMs    map[string]int64
	Permissions  map[string]any
	Approval     string
	Legacy       map[string]any
}

func schema(properties map[string]any, required []string) map[string]any {
	if required == nil {
		required = []string{}
	}
	return map[string]any{
		"type": "object", "additionalProperties": false,
		"properties": properties, "required": required,
	}
}

func propString() map[string]any     { return map[string]any{"type": "string"} }
func propStringMin1() map[string]any { return map[string]any{"type": "string", "minLength": int64(1)} }
func propInt(min, max int64) map[string]any {
	p := map[string]any{"type": "integer", "minimum": min}
	if max > 0 {
		p["maximum"] = max
	}
	return p
}

func buildSpec(name, description, owner, risk, idempotency, scope, workspace string,
	properties map[string]any, required []string, approval string, defaultMs, maximumMs int64) Spec {
	scopes := []string{}
	if scope != "" {
		scopes = []string{scope}
	}
	return Spec{
		Name: name, Version: "1.0.0", Owner: owner, Description: description,
		InputSchema: schema(properties, required), OutputSchema: map[string]any{"type": "object"},
		Risk: risk, Idempotency: idempotency,
		TimeoutMs:   map[string]int64{"default": defaultMs, "maximum": maximumMs},
		Permissions: map[string]any{"required_scopes": scopes, "workspace": workspace},
		Approval:    approval,
		Legacy:      map[string]any{"name": name, "string_result": true},
	}
}

// BuildSpecs mirrors registry.build_specs: the 17 legacy tool names projected
// onto executable ToolSpec policies (descriptions verbatim, schemas identical).
func BuildSpecs() []Spec {
	path := map[string]any{"path": propString()}
	etag := map[string]any{
		"if_match":      propString(),
		"if_none_match": map[string]any{"type": "string", "enum": []any{"*"}},
	}
	merge := func(base map[string]any, extra map[string]any) map[string]any {
		out := map[string]any{}
		for k, v := range base {
			out[k] = v
		}
		for k, v := range extra {
			out[k] = v
		}
		return out
	}
	return []Spec{
		buildSpec("read_file", "读取 workspace 内文本文件（带行号）", "artifacts", "read", "idempotent",
			"artifacts:read", "read", merge(path, map[string]any{
				"start": propInt(1, 0), "lines": propInt(1, 2000),
			}), []string{"path"}, "never", 10000, 30000),
		buildSpec("write_file", "写入/覆盖 workspace 内文本文件", "artifacts", "write", "conditional",
			"artifacts:write", "write", merge(merge(path, map[string]any{"content": propString()}), etag),
			[]string{"path", "content"}, "policy", 10000, 30000),
		buildSpec("edit_file", "把文件里的某段原文替换成新内容（逐字匹配，适合精确改代码）", "artifacts",
			"write", "conditional", "artifacts:write", "write", merge(path, map[string]any{
				"old_string": propStringMin1(), "new_string": propString(),
				"old": propStringMin1(), "new": propString(),
				"replace_all": map[string]any{"type": "boolean"}, "if_match": propString(),
			}), []string{"path", "if_match"}, "policy", 10000, 30000),
		buildSpec("list_dir", "列出 workspace 内目录", "artifacts", "read", "idempotent",
			"artifacts:read", "read", merge(path, map[string]any{
				"cursor":      map[string]any{"type": []any{"string", "null"}},
				"max_entries": propInt(1, 1000),
			}), nil, "never", 10000, 30000),
		buildSpec("make_dir", "创建目录", "artifacts", "write", "idempotent",
			"artifacts:write", "write", path, []string{"path"}, "policy", 10000, 30000),
		buildSpec("delete_path", "删除 workspace 内的文件或目录（不可恢复）", "artifacts", "destructive",
			"non_idempotent", "artifacts:write", "write", merge(path, map[string]any{"if_match": propString()}),
			[]string{"path", "if_match"}, "always", 10000, 30000),
		buildSpec("move_path", "移动/重命名文件或目录", "artifacts", "destructive", "non_idempotent",
			"artifacts:write", "write", map[string]any{
				"src": propString(), "dst": propString(),
				"if_match": propString(), "if_none_match": map[string]any{"type": "string", "enum": []any{"*"}},
			}, []string{"src", "dst"}, "policy", 10000, 30000),
		buildSpec("copy_path", "复制文件或目录", "artifacts", "write", "conditional",
			"artifacts:write", "write", map[string]any{
				"src": propString(), "dst": propString(),
				"if_none_match": map[string]any{"type": "string", "enum": []any{"*"}},
			}, []string{"src", "dst"}, "policy", 10000, 30000),
		buildSpec("search_files", "在 workspace 内按正则搜索（隔离进程 + 超时）", "artifacts", "read",
			"idempotent", "artifacts:read", "read", merge(map[string]any{
				"pattern": propStringMin1(),
			}, merge(path, map[string]any{
				"max_hits": propInt(1, 1000), "timeout_ms": propInt(1, 30000),
			})), []string{"pattern"}, "never", 10000, 30000),
		buildSpec("run_shell", "在隔离 workspace 内执行 shell 命令（20s 超时 + 危险命令拦截）", "tools",
			"privileged", "non_idempotent", "", "write",
			map[string]any{"command": propStringMin1()}, []string{"command"}, "always", 20000, 60000),
		buildSpec("run_python", "用受控 Python 执行代码（20s 超时 + 资源限额）", "tools", "privileged",
			"non_idempotent", "", "write",
			map[string]any{"code": propStringMin1()}, []string{"code"}, "always", 20000, 60000),
		buildSpec("fetch_url", "抓取网页并抽取正文（由 web 服务执行 SSRF 与大小政策）", "web", "read",
			"idempotent", "web:read", "none", map[string]any{
				"url": propString(), "max_chars": propInt(1, 100000),
			}, []string{"url"}, "never", 25000, 30000),
		buildSpec("web_search", "网络搜索（由 web 服务选择供应商）", "web", "read", "idempotent",
			"web:read", "none", map[string]any{
				"query": propStringMin1(), "max_results": propInt(1, 20),
			}, []string{"query"}, "never", 25000, 30000),
		buildSpec("read_document", "读取 pdf/docx/xlsx/纯文本 的内容（隔离解析）", "artifacts", "read",
			"idempotent", "artifacts:read", "read", merge(path, map[string]any{
				"max_chars": propInt(1, 100000),
			}), []string{"path"}, "never", 10000, 30000),
		buildSpec("system_info", "查看允许公开的主机概况（不返回进程或宿主路径）", "tools", "read",
			"idempotent", "", "none", map[string]any{}, nil, "never", 10000, 30000),
		buildSpec("memory_save", "把值得长期记住的事写入记忆", "memory", "write", "conditional",
			"memory:write", "none", map[string]any{
				"text": propStringMin1(), "kind": propStringMin1(),
			}, []string{"text"}, "policy", 10000, 30000),
		buildSpec("memory_search", "按关键词检索长期记忆", "memory", "read", "idempotent",
			"memory:read", "none", map[string]any{
				"query": propStringMin1(), "limit": propInt(1, 50),
			}, []string{"query"}, "never", 10000, 30000),
	}
}

// Registry mirrors registry.ToolRegistry: keyed by (name, major version),
// insertion-ordered, duplicate name+major rejected at construction.
type Registry struct {
	specs map[[2]string]Spec
	order [][2]string
}

// NewRegistry mirrors ToolRegistry.__init__ (nil specs → BuildSpecs()).
// A duplicate name+major raises the owner's bare ValueError text.
func NewRegistry(specs []Spec) (*Registry, error) {
	if specs == nil {
		specs = BuildSpecs()
	}
	r := &Registry{specs: map[[2]string]Spec{}}
	for _, s := range specs {
		key := [2]string{s.Name, majorVersion(s.Version)}
		if _, exists := r.specs[key]; exists {
			return nil, fmt.Errorf("duplicate tool name+major: %s", s.Name)
		}
		r.specs[key] = s
		r.order = append(r.order, key)
	}
	return r, nil
}

// majorVersion mirrors version.split(".", 1)[0].
func majorVersion(version string) string {
	major, _, _ := strings.Cut(version, ".")
	return major
}

// Get mirrors ToolRegistry.get: resolve by name+major, then require the exact
// version. Unknown name → NOT_FOUND "tool is not registered: {name}"; known
// name with a different exact version → "tool version is not registered:
// {name}@{version}".
func (r *Registry) Get(name, version string) (Spec, error) {
	spec, ok := r.specs[[2]string{name, majorVersion(version)}]
	if !ok {
		return Spec{}, newError("NOT_FOUND", "tool is not registered: "+name)
	}
	if spec.Version != version {
		return Spec{}, newError("NOT_FOUND", fmt.Sprintf("tool version is not registered: %s@%s", name, version))
	}
	return spec, nil
}

// List mirrors ToolRegistry.list's insertion order (Python dict order).
func (r *Registry) List() []Spec {
	out := make([]Spec, 0, len(r.order))
	for _, key := range r.order {
		out = append(out, r.specs[key])
	}
	return out
}
