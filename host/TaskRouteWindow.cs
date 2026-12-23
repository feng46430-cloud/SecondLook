using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;

namespace SecondLook;

internal sealed class TaskRouteOption
{
    public string Provider { get; set; } = "follow";
    public string Model { get; set; } = "follow";
    public string Effort { get; set; } = "follow";

    public TaskRouteOption Clone() => new()
    {
        Provider = Provider,
        Model = Model,
        Effort = Effort,
    };
}

internal sealed class CustomApiOption
{
    public string Id { get; set; } = "";
    public string Name { get; set; } = "";
    public string BaseUrl { get; set; } = "";
    public string ApiKey { get; set; } = "";
    public string Models { get; set; } = "";
    public List<string>? FetchedModels { get; set; }

    public CustomApiOption Clone() => new()
    {
        Id = Id,
        Name = Name,
        BaseUrl = BaseUrl,
        ApiKey = ApiKey,
        Models = Models,
        FetchedModels = FetchedModels != null ? new List<string>(FetchedModels) : new List<string>(),
    };

    public List<string> ParsedModels()
    {
        var list = new List<string>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var raw in Regex.Split(Models ?? "", @"[,;\n，；]+"))
        {
            var m = raw.Trim();
            if (!string.IsNullOrEmpty(m) && seen.Add(m))
                list.Add(m);
        }
        if (FetchedModels != null)
        {
            foreach (var raw in FetchedModels)
            {
                var m = (raw ?? "").Trim();
                if (!string.IsNullOrEmpty(m) && seen.Add(m))
                    list.Add(m);
            }
        }
        return list;
    }
}

internal sealed class TaskRouteCatalogItem
{
    public string Provider { get; init; } = "";
    public string Id { get; init; } = "";
    public string Name { get; init; } = "";
    public string ApiName { get; init; } = "";
    public List<string> Efforts { get; init; } = new();
}

internal sealed class TaskRouteWindow : Window
{
    internal static readonly string[] PlatformBuckets = { "AGY", "Codex" };

    internal static readonly (string Key, string Label, string Hint)[] TaskDefs =
    {
        ("realtime", "执行期盯梢", "高频盯偏航与轻拍"),
        ("handin", "停手交卷", "主 AI 停手后的最终把关"),
        ("draft", "审阅草稿", "主动审阅草稿时"),
        ("consult", "自由讨论", "@另想 或面板直接对话"),
    };

    private static readonly string[] EffortOrder = { "low", "medium", "high", "xhigh" };
    private static readonly HttpClient ProbeClient = new() { Timeout = TimeSpan.FromSeconds(8) };

    private sealed class ModelChoice
    {
        public string Provider { get; init; } = "follow";
        public string ModelId { get; init; } = "follow";
        public string Display { get; init; } = "跟随当前对话主模型";
        public List<string> Efforts { get; init; } = new();
        public override string ToString() => Display;
    }

    private sealed class EffortChoice
    {
        public string Value { get; init; } = "follow";
        public string Display { get; init; } = "跟随默认";
        public override string ToString() => Display;
    }

    private sealed class CustomApiRowControls
    {
        public string Id { get; init; } = "";
        public Border Container { get; init; } = null!;
        public TextBox NameBox { get; init; } = null!;
        public TextBox UrlBox { get; init; } = null!;
        public PasswordBox KeyBox { get; init; } = null!;
        public TextBox ModelsBox { get; init; } = null!;
        public TextBlock StatusText { get; init; } = null!;
        public Button ProbeBtn { get; init; } = null!;
        public List<string> FetchedModels { get; set; } = new();
        public string LastFetchUrl { get; set; } = "";
        public string LastFetchSig { get; set; } = "";
        public int FetchSeq { get; set; }
    }

    private readonly List<TaskRouteCatalogItem> _baseCatalog;
    private readonly Action<Dictionary<string, Dictionary<string, TaskRouteOption>>, List<CustomApiOption>> _onSave;
    private readonly Dictionary<string, Dictionary<string, (ComboBox ModelBox, ComboBox EffortBox)>> _rows =
        new(StringComparer.OrdinalIgnoreCase);
    private readonly List<CustomApiRowControls> _customRows = new();
    private readonly StackPanel _customListPanel;
    private readonly TextBlock _customEmptyHint;
    private bool _refreshingChoices;

    public TaskRouteWindow(
        Dictionary<string, Dictionary<string, TaskRouteOption>> currentRoutes,
        List<TaskRouteCatalogItem> catalog,
        Action<Dictionary<string, Dictionary<string, TaskRouteOption>>> onSave)
        : this(currentRoutes, new List<CustomApiOption>(), catalog, (r, _) => onSave(r))
    {
    }

    public TaskRouteWindow(
        Dictionary<string, Dictionary<string, TaskRouteOption>> currentRoutes,
        List<CustomApiOption>? currentCustomApis,
        List<TaskRouteCatalogItem> catalog,
        Action<Dictionary<string, Dictionary<string, TaskRouteOption>>, List<CustomApiOption>> onSave)
    {
        _baseCatalog = (catalog ?? new List<TaskRouteCatalogItem>())
            .Where(c => !IsCustomProvider(c.Provider))
            .ToList();
        _onSave = onSave;

        Title = "另想 · 任务路由配置";
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        ResizeMode = ResizeMode.NoResize;
        SizeToContent = SizeToContent.WidthAndHeight;
        ShowInTaskbar = true;
        Topmost = true;
        Background = new SolidColorBrush(System.Windows.Media.Color.FromRgb(245, 247, 251));
        FontFamily = new System.Windows.Media.FontFamily("Microsoft YaHei UI, Segoe UI");

        var root = new Border
        {
            Margin = new Thickness(16),
            Padding = new Thickness(18),
            CornerRadius = new CornerRadius(12),
            Background = System.Windows.Media.Brushes.White,
            BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(226, 230, 238)),
            BorderThickness = new Thickness(1),
        };

        var outer = new StackPanel { Width = 660 };
        outer.Children.Add(new TextBlock
        {
            Text = "按平台与任务分层路由模型与思考深度",
            FontSize = 15,
            FontWeight = FontWeights.SemiBold,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(28, 32, 43)),
        });
        outer.Children.Add(new TextBlock
        {
            Text = "AGY 与 Codex 各自独立预制 4 类任务（自家模型排前，低频审稿/讨论也支持跨平台或自定义兼容 API）。\n建议：执行期盯梢与停手交卷尽量同模型只升思考深度，可共享热缓存显著省流。",
            FontSize = 12,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 4, 0, 12),
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(102, 110, 128)),
        });

        var scroll = new ScrollViewer
        {
            MaxHeight = 620,
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
            Padding = new Thickness(0, 0, 4, 0),
        };
        var bucketsStack = new StackPanel();

        // Custom OpenAI-compatible APIs card
        var customCard = new Border
        {
            Margin = new Thickness(0, 0, 0, 12),
            Padding = new Thickness(14, 12, 14, 10),
            CornerRadius = new CornerRadius(10),
            Background = new SolidColorBrush(System.Windows.Media.Color.FromRgb(248, 250, 255)),
            BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(218, 226, 244)),
            BorderThickness = new Thickness(1),
        };
        var customCardStack = new StackPanel();
        var customHeader = new DockPanel { Margin = new Thickness(0, 0, 0, 4) };
        var addApiBtn = new Button
        {
            Content = "+ 新增兼容 API",
            Padding = new Thickness(10, 4, 10, 4),
            FontSize = 11.5,
        };
        DockPanel.SetDock(addApiBtn, Dock.Right);
        customHeader.Children.Add(addApiBtn);
        customHeader.Children.Add(new TextBlock
        {
            Text = "自定义兼容 API（OpenAI Chat Completions 兼容）",
            FontSize = 13,
            FontWeight = FontWeights.SemiBold,
            VerticalAlignment = VerticalAlignment.Center,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(42, 50, 74)),
        });
        customCardStack.Children.Add(customHeader);
        customCardStack.Children.Add(new TextBlock
        {
            Text = "支持 DeepSeek / 火山 / OpenRouter / Gemini 兼容端点等，填完自动出现在下方下拉框；Key 支持直填或 $ENV_VAR。\n密钥仅留本机 AppData，不进日志与同步区；外网第三方 API 仅建议用于个人项目。",
            FontSize = 11,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 0, 0, 8),
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(110, 118, 136)),
        });
        _customEmptyHint = new TextBlock
        {
            Text = "尚未添加自定义兼容 API。点击右上角「+ 新增兼容 API」即可接入。",
            FontSize = 11.5,
            Margin = new Thickness(0, 2, 0, 2),
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(140, 148, 166)),
        };
        _customListPanel = new StackPanel();
        customCardStack.Children.Add(_customEmptyHint);
        customCardStack.Children.Add(_customListPanel);
        customCard.Child = customCardStack;
        bucketsStack.Children.Add(customCard);

        addApiBtn.Click += (_, _) =>
        {
            AddCustomApiRow(new CustomApiOption
            {
                Id = "api-" + Guid.NewGuid().ToString("N")[..8],
                Name = "",
                BaseUrl = "",
                ApiKey = "",
                Models = "",
            });
            RefreshAllModelDropdowns();
        };

        foreach (var api in currentCustomApis ?? new List<CustomApiOption>())
        {
            var copy = api.Clone();
            if (string.IsNullOrWhiteSpace(copy.Id))
                copy.Id = "api-" + Guid.NewGuid().ToString("N")[..8];
            AddCustomApiRow(copy);
        }
        UpdateCustomEmptyHint();

        foreach (var plat in PlatformBuckets)
        {
            var bucketMap = new Dictionary<string, (ComboBox ModelBox, ComboBox EffortBox)>(StringComparer.OrdinalIgnoreCase);
            _rows[plat] = bucketMap;

            Dictionary<string, TaskRouteOption>? existingBucket = null;
            if (currentRoutes != null)
            {
                existingBucket = currentRoutes.FirstOrDefault(kv =>
                    string.Equals(kv.Key, plat, StringComparison.OrdinalIgnoreCase)).Value;
            }

            var card = new Border
            {
                Margin = new Thickness(0, 0, 0, 12),
                Padding = new Thickness(14, 12, 14, 10),
                CornerRadius = new CornerRadius(10),
                Background = new SolidColorBrush(System.Windows.Media.Color.FromRgb(250, 251, 254)),
                BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(226, 231, 242)),
                BorderThickness = new Thickness(1),
            };
            var cardStack = new StackPanel();
            cardStack.Children.Add(new TextBlock
            {
                Text = plat == "AGY" ? "AGY 平台会话（在 AGY 聊天时生效）" : "Codex 平台会话（在 Codex 聊天时生效）",
                FontSize = 13,
                FontWeight = FontWeights.SemiBold,
                Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(42, 50, 74)),
                Margin = new Thickness(0, 0, 0, 8),
            });

            var grid = new Grid();
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(160) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(314) });
            grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(136) });

            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            AddHeader(grid, 0, "任务");
            AddHeader(grid, 1, "模型（自家优先，自定义置底）");
            AddHeader(grid, 2, "思考深度");

            for (int i = 0; i < TaskDefs.Length; i++)
            {
                var (key, label, hint) = TaskDefs[i];
                int rowIdx = i + 1;
                grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

                var labelPanel = new StackPanel { Margin = new Thickness(0, 6, 10, 6), VerticalAlignment = VerticalAlignment.Center };
                labelPanel.Children.Add(new TextBlock
                {
                    Text = label,
                    FontSize = 12.5,
                    FontWeight = FontWeights.Medium,
                    Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(32, 36, 48)),
                });
                labelPanel.Children.Add(new TextBlock
                {
                    Text = hint,
                    FontSize = 11,
                    Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(120, 128, 145)),
                    Margin = new Thickness(0, 1, 0, 0),
                });
                Grid.SetRow(labelPanel, rowIdx);
                Grid.SetColumn(labelPanel, 0);
                grid.Children.Add(labelPanel);

                TaskRouteOption init = new();
                if (existingBucket != null)
                {
                    var match = existingBucket.FirstOrDefault(kv =>
                        string.Equals(kv.Key, key, StringComparison.OrdinalIgnoreCase)).Value;
                    if (match != null)
                        init = match.Clone();
                }

                var modelBox = new ComboBox
                {
                    Margin = new Thickness(0, 6, 10, 6),
                    Height = 30,
                    VerticalContentAlignment = VerticalAlignment.Center,
                    FontSize = 12,
                    IsTextSearchEnabled = true,
                    ItemsPanel = new ItemsPanelTemplate(new FrameworkElementFactory(typeof(VirtualizingStackPanel))),
                };
                var effortBox = new ComboBox
                {
                    Margin = new Thickness(0, 6, 0, 6),
                    Height = 30,
                    VerticalContentAlignment = VerticalAlignment.Center,
                    FontSize = 12,
                };

                PopulateModelChoices(modelBox, plat, init);
                PopulateEffortChoices(effortBox, modelBox.SelectedItem as ModelChoice, init.Effort);

                modelBox.SelectionChanged += (_, _) =>
                {
                    if (_refreshingChoices) return;
                    var prevEff = (effortBox.SelectedItem as EffortChoice)?.Value ?? "follow";
                    PopulateEffortChoices(effortBox, modelBox.SelectedItem as ModelChoice, prevEff);
                };

                Grid.SetRow(modelBox, rowIdx);
                Grid.SetColumn(modelBox, 1);
                Grid.SetRow(effortBox, rowIdx);
                Grid.SetColumn(effortBox, 2);
                grid.Children.Add(modelBox);
                grid.Children.Add(effortBox);
                bucketMap[key] = (modelBox, effortBox);
            }

            cardStack.Children.Add(grid);
            card.Child = cardStack;
            bucketsStack.Children.Add(card);
        }

        scroll.Content = bucketsStack;
        outer.Children.Add(scroll);

        var footer = new DockPanel { Margin = new Thickness(0, 10, 0, 0) };
        var resetBtn = new Button
        {
            Content = "全部重置为跟随",
            Padding = new Thickness(12, 6, 12, 6),
            FontSize = 12,
        };
        resetBtn.Click += (_, _) =>
        {
            foreach (var bucket in _rows.Values)
            {
                foreach (var (mb, eb) in bucket.Values)
                {
                    mb.SelectedIndex = 0;
                    PopulateEffortChoices(eb, mb.SelectedItem as ModelChoice, "follow");
                }
            }
        };
        DockPanel.SetDock(resetBtn, Dock.Left);
        footer.Children.Add(resetBtn);

        var rightBtns = new StackPanel { Orientation = Orientation.Horizontal, HorizontalAlignment = HorizontalAlignment.Right };
        var cancelBtn = new Button
        {
            Content = "取消",
            Padding = new Thickness(14, 6, 14, 6),
            Margin = new Thickness(0, 0, 8, 0),
            FontSize = 12,
            IsCancel = true,
        };
        cancelBtn.Click += (_, _) => Close();
        var saveBtn = new Button
        {
            Content = "保存并生效",
            Padding = new Thickness(16, 6, 16, 6),
            FontSize = 12,
            IsDefault = true,
            Background = new SolidColorBrush(System.Windows.Media.Color.FromRgb(82, 98, 226)),
            Foreground = System.Windows.Media.Brushes.White,
            BorderThickness = new Thickness(0),
        };
        saveBtn.Click += (_, _) =>
        {
            var routes = CollectRoutes();
            var apis = CollectCustomApis();
            _onSave(routes, apis);
            Close();
        };
        rightBtns.Children.Add(cancelBtn);
        rightBtns.Children.Add(saveBtn);
        footer.Children.Add(rightBtns);
        outer.Children.Add(footer);

        root.Child = outer;
        Content = root;
    }

    private static bool IsCustomProvider(string? provider) =>
        !string.IsNullOrEmpty(provider) && provider.StartsWith("Custom:", StringComparison.OrdinalIgnoreCase);

    private void UpdateCustomEmptyHint()
    {
        _customEmptyHint.Visibility = _customRows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private static string ResolveProbeApiKey(string raw)
    {
        var val = (raw ?? "").Trim();
        if (string.IsNullOrEmpty(val)) return "";
        var m = Regex.Match(val, @"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$|^\$([A-Za-z_][A-Za-z0-9_]*)$");
        if (m.Success)
        {
            var envName = !string.IsNullOrEmpty(m.Groups[1].Value) ? m.Groups[1].Value : m.Groups[2].Value;
            return (Environment.GetEnvironmentVariable(envName) ?? "").Trim();
        }
        return val;
    }

    private static string ResolveModelsEndpoint(string baseUrl)
    {
        var url = (baseUrl ?? "").Trim().TrimEnd('/');
        if (string.IsNullOrEmpty(url)) return "";
        if (url.EndsWith("/chat/completions", StringComparison.OrdinalIgnoreCase))
            url = url[..^"/chat/completions".Length].TrimEnd('/');
        if (url.EndsWith("/models", StringComparison.OrdinalIgnoreCase))
            return url;
        return url + "/models";
    }

    private static StackPanel WrapLabeledField(
        string label,
        FrameworkElement input,
        string placeholder,
        Action<Action> subscribeChange,
        Func<bool> isEmpty,
        Thickness? margin = null)
    {
        var panel = new StackPanel { Margin = margin ?? new Thickness(0) };
        panel.Children.Add(new TextBlock
        {
            Text = label,
            FontSize = 11,
            FontWeight = FontWeights.Medium,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(91, 100, 120)),
            Margin = new Thickness(1, 0, 0, 3),
        });
        var boxGrid = new Grid();
        boxGrid.Children.Add(input);
        var ph = new TextBlock
        {
            Text = placeholder,
            FontSize = 11.5,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(160, 168, 184)),
            Margin = new Thickness(8, 0, 8, 0),
            VerticalAlignment = VerticalAlignment.Center,
            IsHitTestVisible = false,
            TextTrimming = TextTrimming.CharacterEllipsis,
            Visibility = isEmpty() ? Visibility.Visible : Visibility.Collapsed,
        };
        boxGrid.Children.Add(ph);
        subscribeChange(() => ph.Visibility = isEmpty() ? Visibility.Visible : Visibility.Collapsed);
        panel.Children.Add(boxGrid);
        return panel;
    }

    private static string DeriveApiNameFromUrl(string baseUrl)
    {
        if (!Uri.TryCreate((baseUrl ?? "").Trim(), UriKind.Absolute, out var uri) || string.IsNullOrWhiteSpace(uri.Host))
            return "";
        var host = uri.Host.Trim().ToLowerInvariant();
        if (host.StartsWith("www.")) host = host[4..];
        if (host.StartsWith("api.")) host = host[4..];
        var seg = host.Split('.')[0];
        return string.IsNullOrWhiteSpace(seg) ? host : seg;
    }

    private static List<string> ParseModelsFromResponse(string body)
    {
        var list = new List<string>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        using var doc = JsonDocument.Parse(body);
        if (doc.RootElement.TryGetProperty("data", out var dataEl) && dataEl.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in dataEl.EnumerateArray())
            {
                if (item.ValueKind == JsonValueKind.Object
                    && item.TryGetProperty("id", out var idEl)
                    && idEl.ValueKind == JsonValueKind.String)
                {
                    var id = (idEl.GetString() ?? "").Trim();
                    if (!string.IsNullOrEmpty(id) && seen.Add(id))
                        list.Add(id);
                }
            }
        }
        else if (doc.RootElement.TryGetProperty("models", out var modelsEl) && modelsEl.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in modelsEl.EnumerateArray())
            {
                if (item.ValueKind == JsonValueKind.String)
                {
                    var id = (item.GetString() ?? "").Trim();
                    if (!string.IsNullOrEmpty(id) && seen.Add(id))
                        list.Add(id);
                }
                else if (item.ValueKind == JsonValueKind.Object)
                {
                    string? raw = null;
                    if (item.TryGetProperty("id", out var idEl) && idEl.ValueKind == JsonValueKind.String)
                        raw = idEl.GetString();
                    else if (item.TryGetProperty("name", out var nmEl) && nmEl.ValueKind == JsonValueKind.String)
                        raw = nmEl.GetString();
                    var id = (raw ?? "").Trim();
                    if (!string.IsNullOrEmpty(id) && seen.Add(id))
                        list.Add(id);
                }
            }
        }
        list.Sort(StringComparer.OrdinalIgnoreCase);
        return list;
    }

    private async Task FetchModelsAsync(CustomApiRowControls row, bool force)
    {
        var rawUrl = (row.UrlBox.Text ?? "").Trim().TrimEnd('/');
        var endpoint = ResolveModelsEndpoint(rawUrl);
        var key = ResolveProbeApiKey(row.KeyBox.Password);
        var sig = $"{endpoint}|{key}";

        if (!force)
        {
            if (string.IsNullOrEmpty(rawUrl)
                || !Uri.TryCreate(rawUrl, UriKind.Absolute, out var uri)
                || (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps)
                || string.IsNullOrWhiteSpace(uri.Host))
                return;
            if (sig == row.LastFetchSig)
                return;
        }
        else if (string.IsNullOrEmpty(endpoint))
        {
            row.StatusText.Visibility = Visibility.Visible;
            row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(190, 72, 72));
            row.StatusText.Text = "× 请先填 Base URL";
            return;
        }

        int seq = ++row.FetchSeq;
        row.ProbeBtn.IsEnabled = false;
        row.StatusText.Visibility = Visibility.Visible;
        row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(110, 118, 136));
        row.StatusText.Text = "正在拉取模型列表…";
        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Get, endpoint);
            if (!string.IsNullOrEmpty(key))
                req.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
            using var resp = await ProbeClient.SendAsync(req);
            if (seq != row.FetchSeq || !_customRows.Contains(row)) return;
            if (!resp.IsSuccessStatusCode)
            {
                int code = (int)resp.StatusCode;
                row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(190, 72, 72));
                row.StatusText.Text = code is 401 or 403
                    ? $"× HTTP {code}（请检查 API Key）"
                    : $"× HTTP {code}（无法拉取，可手动填模型名）";
                return;
            }
            var body = await resp.Content.ReadAsStringAsync();
            if (seq != row.FetchSeq || !_customRows.Contains(row)) return;
            List<string> models;
            try
            {
                models = ParseModelsFromResponse(body);
            }
            catch
            {
                models = new List<string>();
            }
            row.LastFetchUrl = rawUrl;
            row.LastFetchSig = sig;
            if (models.Count > 0)
            {
                row.FetchedModels = models;
                if (string.IsNullOrWhiteSpace(row.NameBox.Text))
                {
                    var derived = DeriveApiNameFromUrl(rawUrl);
                    if (!string.IsNullOrEmpty(derived))
                        row.NameBox.Text = derived;
                }
                RefreshAllModelDropdowns();
                row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(42, 148, 86));
                row.StatusText.Text = $"✓ 已拉取 {models.Count} 个模型，请在下方下拉栏选择";
            }
            else
            {
                row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(186, 126, 38));
                row.StatusText.Text = "✓ 已连通但未返回模型列表，可在下方手动补充模型名";
            }
        }
        catch (TaskCanceledException)
        {
            if (seq != row.FetchSeq || !_customRows.Contains(row)) return;
            row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(190, 72, 72));
            row.StatusText.Text = "× 超时 (8s)";
        }
        catch
        {
            if (seq != row.FetchSeq || !_customRows.Contains(row)) return;
            row.StatusText.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(190, 72, 72));
            row.StatusText.Text = "× 无法自动拉取，可手动填模型名";
        }
        finally
        {
            if (seq == row.FetchSeq && _customRows.Contains(row))
                row.ProbeBtn.IsEnabled = true;
        }
    }

    private void AddCustomApiRow(CustomApiOption api)
    {
        var container = new Border
        {
            Margin = new Thickness(0, 0, 0, 8),
            Padding = new Thickness(10, 8, 10, 9),
            CornerRadius = new CornerRadius(7),
            Background = System.Windows.Media.Brushes.White,
            BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(222, 228, 240)),
            BorderThickness = new Thickness(1),
        };
        var stack = new StackPanel();

        // Row 1: Name, Base URL, Fetch Models, Delete
        var r1 = new Grid();
        r1.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(120) });
        r1.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        r1.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        r1.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });

        var nameBox = new TextBox
        {
            Text = api.Name ?? "",
            Height = 28,
            Padding = new Thickness(6, 0, 6, 0),
            VerticalContentAlignment = VerticalAlignment.Center,
            FontSize = 11.5,
            ToolTip = "名称（可留空，拉取模型后自动从 URL 推导）",
        };
        var urlBox = new TextBox
        {
            Text = api.BaseUrl ?? "",
            Height = 28,
            Padding = new Thickness(6, 0, 6, 0),
            VerticalContentAlignment = VerticalAlignment.Center,
            FontSize = 11.5,
            ToolTip = "Base URL（例如 https://api.deepseek.com/v1）",
        };
        var probeBtn = new Button
        {
            Content = "拉取模型",
            Padding = new Thickness(10, 2, 10, 2),
            Height = 28,
            Margin = new Thickness(0, 0, 6, 0),
            VerticalAlignment = VerticalAlignment.Bottom,
            FontSize = 11.5,
        };
        var delBtn = new Button
        {
            Content = "删除",
            Padding = new Thickness(10, 2, 10, 2),
            Height = 28,
            VerticalAlignment = VerticalAlignment.Bottom,
            FontSize = 11.5,
        };

        var nameField = WrapLabeledField(
            "名称（可留空）", nameBox, "自动取域名",
            h => nameBox.TextChanged += (_, _) => h(),
            () => string.IsNullOrEmpty(nameBox.Text),
            new Thickness(0, 0, 8, 0));
        var urlField = WrapLabeledField(
            "Base URL", urlBox, "https://api.deepseek.com/v1",
            h => urlBox.TextChanged += (_, _) => h(),
            () => string.IsNullOrEmpty(urlBox.Text),
            new Thickness(0, 0, 8, 0));

        Grid.SetColumn(nameField, 0);
        Grid.SetColumn(urlField, 1);
        Grid.SetColumn(probeBtn, 2);
        Grid.SetColumn(delBtn, 3);
        r1.Children.Add(nameField);
        r1.Children.Add(urlField);
        r1.Children.Add(probeBtn);
        r1.Children.Add(delBtn);
        stack.Children.Add(r1);

        // Row 2: API Key (masked PasswordBox) + Optional manual fallback models
        var r2 = new Grid { Margin = new Thickness(0, 8, 0, 0) };
        r2.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(250) });
        r2.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        var keyBox = new PasswordBox
        {
            Password = api.ApiKey ?? "",
            Height = 28,
            Padding = new Thickness(6, 0, 6, 0),
            VerticalContentAlignment = VerticalAlignment.Center,
            FontSize = 11.5,
            ToolTip = "API Key（留空可用于本地 Ollama，或填 $ENV_VAR）",
        };
        var modelsBox = new TextBox
        {
            Text = api.Models ?? "",
            Height = 28,
            Padding = new Thickness(6, 0, 6, 0),
            VerticalContentAlignment = VerticalAlignment.Center,
            FontSize = 11.5,
            ToolTip = "仅当服务端不支持 /models 自动拉取时手动补充（逗号分隔）",
        };
        var keyField = WrapLabeledField(
            "API Key（支持直填或 $ENV_VAR）", keyBox, "sk-... 或留空（本地 Ollama）",
            h => keyBox.PasswordChanged += (_, _) => h(),
            () => string.IsNullOrEmpty(keyBox.Password),
            new Thickness(0, 0, 8, 0));
        var modelsField = WrapLabeledField(
            "手动补充模型（可选，拉取失败时填）", modelsBox, "留空自动用拉取结果，或手填如 deepseek-chat",
            h => modelsBox.TextChanged += (_, _) => h(),
            () => string.IsNullOrEmpty(modelsBox.Text));
        Grid.SetColumn(keyField, 0);
        Grid.SetColumn(modelsField, 1);
        r2.Children.Add(keyField);
        r2.Children.Add(modelsField);
        stack.Children.Add(r2);

        // Row 3: fetch status (shows cached count or hidden until used)
        var initialFetched = api.FetchedModels != null ? new List<string>(api.FetchedModels) : new List<string>();
        var statusText = new TextBlock
        {
            Text = initialFetched.Count > 0 ? $"已缓存 {initialFetched.Count} 个模型（点「拉取模型」可刷新）" : "",
            FontSize = 11,
            Margin = new Thickness(1, 6, 0, 0),
            Visibility = initialFetched.Count > 0 ? Visibility.Visible : Visibility.Collapsed,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(110, 118, 136)),
        };
        stack.Children.Add(statusText);

        container.Child = stack;

        var initUrl = (api.BaseUrl ?? "").Trim().TrimEnd('/');
        var rowCtrl = new CustomApiRowControls
        {
            Id = api.Id,
            Container = container,
            NameBox = nameBox,
            UrlBox = urlBox,
            KeyBox = keyBox,
            ModelsBox = modelsBox,
            StatusText = statusText,
            ProbeBtn = probeBtn,
            FetchedModels = initialFetched,
            LastFetchUrl = initUrl,
            LastFetchSig = initialFetched.Count > 0
                ? $"{ResolveModelsEndpoint(initUrl)}|{ResolveProbeApiKey(api.ApiKey ?? "")}"
                : "",
        };
        _customRows.Add(rowCtrl);
        _customListPanel.Children.Add(container);
        UpdateCustomEmptyHint();

        nameBox.TextChanged += (_, _) => RefreshAllModelDropdowns();
        urlBox.TextChanged += (_, _) =>
        {
            var curUrl = (urlBox.Text ?? "").Trim().TrimEnd('/');
            if (!string.Equals(curUrl, rowCtrl.LastFetchUrl, StringComparison.OrdinalIgnoreCase) && rowCtrl.FetchedModels.Count > 0)
            {
                rowCtrl.FetchedModels = new List<string>();
                rowCtrl.LastFetchSig = "";
                rowCtrl.FetchSeq++;
                statusText.Visibility = Visibility.Collapsed;
            }
            RefreshAllModelDropdowns();
        };
        modelsBox.TextChanged += (_, _) => RefreshAllModelDropdowns();

        urlBox.LostFocus += (_, _) => _ = FetchModelsAsync(rowCtrl, force: false);
        keyBox.LostFocus += (_, _) => _ = FetchModelsAsync(rowCtrl, force: false);

        delBtn.Click += (_, _) =>
        {
            rowCtrl.FetchSeq++;
            _customRows.Remove(rowCtrl);
            _customListPanel.Children.Remove(container);
            UpdateCustomEmptyHint();
            RefreshAllModelDropdowns();
        };

        probeBtn.Click += async (_, _) => await FetchModelsAsync(rowCtrl, force: true);
    }

    private List<TaskRouteCatalogItem> BuildCombinedCatalog()
    {
        var list = new List<TaskRouteCatalogItem>(_baseCatalog);
        foreach (var api in CollectCustomApis())
        {
            if (string.IsNullOrWhiteSpace(api.BaseUrl)) continue;
            var apiLabel = string.IsNullOrWhiteSpace(api.Name) ? api.Id : api.Name.Trim();
            foreach (var m in api.ParsedModels())
            {
                list.Add(new TaskRouteCatalogItem
                {
                    Provider = $"Custom:{api.Id}",
                    Id = m,
                    Name = m,
                    ApiName = apiLabel,
                    Efforts = new List<string>(),
                });
            }
        }
        return list;
    }

    private void RefreshAllModelDropdowns()
    {
        if (_rows.Count == 0) return;
        _refreshingChoices = true;
        try
        {
            foreach (var plat in PlatformBuckets)
            {
                if (!_rows.TryGetValue(plat, out var bucket)) continue;
                foreach (var (mb, eb) in bucket.Values)
                {
                    var curMc = mb.SelectedItem as ModelChoice;
                    var curEc = eb.SelectedItem as EffortChoice;
                    var curOpt = new TaskRouteOption
                    {
                        Provider = curMc?.Provider ?? "follow",
                        Model = curMc?.ModelId ?? "follow",
                        Effort = curEc?.Value ?? "follow",
                    };
                    PopulateModelChoices(mb, plat, curOpt);
                    PopulateEffortChoices(eb, mb.SelectedItem as ModelChoice, curOpt.Effort);
                }
            }
        }
        finally
        {
            _refreshingChoices = false;
        }
    }

    private static void AddHeader(Grid grid, int col, string text)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = 11,
            FontWeight = FontWeights.SemiBold,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(110, 118, 136)),
            Margin = new Thickness(0, 0, col < 2 ? 10 : 0, 4),
        };
        Grid.SetRow(tb, 0);
        Grid.SetColumn(tb, col);
        grid.Children.Add(tb);
    }

    private void PopulateModelChoices(ComboBox box, string hostPlatform, TaskRouteOption current)
    {
        var catalog = BuildCombinedCatalog();
        var choices = new List<ModelChoice>
        {
            new() { Provider = "follow", ModelId = "follow", Display = "跟随当前对话主模型", Efforts = EffortOrder.ToList() },
        };

        var ownItems = catalog.Where(c => string.Equals(c.Provider, hostPlatform, StringComparison.OrdinalIgnoreCase));
        var otherPlatformItems = catalog.Where(c =>
            !IsCustomProvider(c.Provider) && !string.Equals(c.Provider, hostPlatform, StringComparison.OrdinalIgnoreCase));
        var customItems = catalog.Where(c => IsCustomProvider(c.Provider));

        foreach (var item in ownItems)
        {
            string label = string.IsNullOrWhiteSpace(item.Name) || item.Name == item.Id ? item.Id : item.Name;
            choices.Add(new ModelChoice
            {
                Provider = item.Provider,
                ModelId = item.Id,
                Display = label,
                Efforts = item.Efforts.Count > 0 ? new List<string>(item.Efforts) : new List<string>(),
            });
        }
        foreach (var item in otherPlatformItems)
        {
            string baseLabel = string.IsNullOrWhiteSpace(item.Name) || item.Name == item.Id ? item.Id : item.Name;
            choices.Add(new ModelChoice
            {
                Provider = item.Provider,
                ModelId = item.Id,
                Display = $"[跨平台·{item.Provider}] {baseLabel}",
                Efforts = item.Efforts.Count > 0 ? new List<string>(item.Efforts) : new List<string>(),
            });
        }
        foreach (var item in customItems)
        {
            var apiLabel = string.IsNullOrWhiteSpace(item.ApiName) ? item.Provider[7..] : item.ApiName;
            choices.Add(new ModelChoice
            {
                Provider = item.Provider,
                ModelId = item.Id,
                Display = $"[自定义·{apiLabel}] {item.Id}",
                Efforts = new List<string>(),
            });
        }

        ModelChoice selected = choices[0];
        if (!string.Equals(current.Model, "follow", StringComparison.OrdinalIgnoreCase) && !string.IsNullOrWhiteSpace(current.Model))
        {
            var hit = choices.FirstOrDefault(c =>
                string.Equals(c.ModelId, current.Model, StringComparison.Ordinal)
                && (current.Provider == "follow" || string.Equals(c.Provider, current.Provider, StringComparison.OrdinalIgnoreCase)));
            if (hit == null)
            {
                var prov = IsCustomProvider(current.Provider)
                    ? "Custom:" + current.Provider[7..].Trim()
                    : string.Equals(current.Provider, "AGY", StringComparison.OrdinalIgnoreCase) ? "AGY"
                    : string.Equals(current.Provider, "Codex", StringComparison.OrdinalIgnoreCase) ? "Codex"
                    : "follow";
                string display = prov == "follow"
                    ? $"{current.Model} (已存)"
                    : IsCustomProvider(prov)
                        ? $"[自定义] {current.Model} (已存)"
                        : string.Equals(prov, hostPlatform, StringComparison.OrdinalIgnoreCase)
                            ? $"{current.Model} (已存)"
                            : $"[跨平台·{prov}] {current.Model} (已存)";
                hit = new ModelChoice
                {
                    Provider = prov,
                    ModelId = current.Model,
                    Display = display,
                    Efforts = IsCustomProvider(prov) ? new List<string>() : EffortOrder.ToList(),
                };
                choices.Add(hit);
            }
            selected = hit;
        }
        box.ItemsSource = choices;
        box.SelectedItem = selected;
    }

    private static string EffortLabel(string value) => value switch
    {
        "low" => "低 (low)",
        "medium" => "中 (medium)",
        "high" => "高 (high)",
        "xhigh" => "极高 (xhigh)",
        _ => "跟随默认",
    };

    private static void PopulateEffortChoices(ComboBox box, ModelChoice? model, string preferred)
    {
        var effs = (model == null || model.ModelId == "follow")
            ? EffortOrder.ToList()
            : model.Efforts.Where(e => Array.IndexOf(EffortOrder, e.ToLowerInvariant()) >= 0)
                           .Select(e => e.ToLowerInvariant())
                           .Distinct()
                           .OrderBy(e => Array.IndexOf(EffortOrder, e))
                           .ToList();

        var choices = new List<EffortChoice> { new() { Value = "follow", Display = "跟随默认" } };
        foreach (var e in effs)
            choices.Add(new EffortChoice { Value = e, Display = EffortLabel(e) });

        string pref = (preferred ?? "follow").Trim().ToLowerInvariant();
        EffortChoice? chosen = choices.FirstOrDefault(c => c.Value == pref);
        if (chosen == null && pref != "follow" && effs.Count > 0)
        {
            int prefIdx = Array.IndexOf(EffortOrder, pref);
            string? clamped = effs.Where(e => Array.IndexOf(EffortOrder, e) <= prefIdx).LastOrDefault() ?? effs[0];
            chosen = choices.FirstOrDefault(c => c.Value == clamped);
        }
        box.ItemsSource = choices;
        box.SelectedItem = chosen ?? choices[0];
        box.IsEnabled = choices.Count > 1;
    }

    internal List<CustomApiOption> CollectCustomApis()
    {
        var list = new List<CustomApiOption>();
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var row in _customRows)
        {
            var id = (row.Id ?? "").Trim();
            if (string.IsNullOrEmpty(id) || !seen.Add(id)) continue;
            var name = (row.NameBox.Text ?? "").Trim();
            var url = (row.UrlBox.Text ?? "").Trim().TrimEnd('/');
            var key = (row.KeyBox.Password ?? "").Trim();
            var models = (row.ModelsBox.Text ?? "").Trim();
            // Skip completely blank newly-added rows on save.
            if (string.IsNullOrEmpty(name) && string.IsNullOrEmpty(url) && string.IsNullOrEmpty(key) && string.IsNullOrEmpty(models) && row.FetchedModels.Count == 0)
                continue;
            var resolvedName = string.IsNullOrEmpty(name) ? DeriveApiNameFromUrl(url) : name;
            list.Add(new CustomApiOption
            {
                Id = id,
                Name = string.IsNullOrEmpty(resolvedName) ? id : resolvedName,
                BaseUrl = url,
                ApiKey = key,
                Models = models,
                FetchedModels = new List<string>(row.FetchedModels),
            });
        }
        return list;
    }

    internal Dictionary<string, Dictionary<string, TaskRouteOption>> CollectRoutes()
    {
        var result = new Dictionary<string, Dictionary<string, TaskRouteOption>>(StringComparer.OrdinalIgnoreCase);
        foreach (var plat in PlatformBuckets)
        {
            var map = new Dictionary<string, TaskRouteOption>(StringComparer.OrdinalIgnoreCase);
            var bucket = _rows[plat];
            foreach (var (key, _, _) in TaskDefs)
            {
                var (mb, eb) = bucket[key];
                var mc = mb.SelectedItem as ModelChoice;
                var ec = eb.SelectedItem as EffortChoice;
                map[key] = new TaskRouteOption
                {
                    Provider = mc?.Provider ?? "follow",
                    Model = mc?.ModelId ?? "follow",
                    Effort = ec?.Value ?? "follow",
                };
            }
            result[plat] = map;
        }
        return result;
    }
}
