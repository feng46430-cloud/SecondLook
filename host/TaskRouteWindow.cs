using System;
using System.Collections.Generic;
using System.Linq;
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

internal sealed class TaskRouteCatalogItem
{
    public string Provider { get; init; } = "";
    public string Id { get; init; } = "";
    public string Name { get; init; } = "";
    public List<string> Efforts { get; init; } = new();
}

internal sealed class TaskRouteWindow : Window
{
    internal static readonly (string Key, string Label, string Hint)[] TaskDefs =
    {
        ("realtime", "执行期盯梢", "高频盯偏航与轻拍"),
        ("handin", "停手交卷", "主 AI 停手后的最终把关"),
        ("draft", "审阅草稿", "主动点审草稿时"),
        ("consult", "自由讨论", "@另想 或面板直接对话"),
    };

    private static readonly string[] EffortOrder = { "low", "medium", "high", "xhigh" };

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

    private readonly List<TaskRouteCatalogItem> _catalog;
    private readonly Action<Dictionary<string, TaskRouteOption>> _onSave;
    private readonly Dictionary<string, (ComboBox ModelBox, ComboBox EffortBox)> _rows = new();

    public TaskRouteWindow(
        Dictionary<string, TaskRouteOption> currentRoutes,
        List<TaskRouteCatalogItem> catalog,
        Action<Dictionary<string, TaskRouteOption>> onSave)
    {
        _catalog = catalog ?? new List<TaskRouteCatalogItem>();
        _onSave = onSave;

        Title = "另想 · 任务路由配置";
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        ResizeMode = ResizeMode.NoResize;
        SizeToContent = SizeToContent.WidthAndHeight;
        ShowInTaskbar = true;
        Topmost = true;
        Background = new SolidColorBrush(System.Windows.Media.Color.FromRgb(248, 249, 252));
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

        var stack = new StackPanel { MinWidth = 560 };
        stack.Children.Add(new TextBlock
        {
            Text = "按任务分层路由模型与思考深度",
            FontSize = 15,
            FontWeight = FontWeights.SemiBold,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(28, 32, 43)),
        });
        stack.Children.Add(new TextBlock
        {
            Text = "不再受当前聊天窗口平台限制；AGY / Codex 仅作模型归类，任一任务均可跨通道指定。",
            FontSize = 12,
            Margin = new Thickness(0, 4, 0, 14),
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(102, 110, 128)),
        });

        var grid = new Grid();
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(168) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(250) });
        grid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(142) });

        grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        AddHeader(grid, 0, "任务");
        AddHeader(grid, 1, "模型");
        AddHeader(grid, 2, "思考深度");

        for (int i = 0; i < TaskDefs.Length; i++)
        {
            var (key, label, hint) = TaskDefs[i];
            int rowIdx = i + 1;
            grid.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

            var labelPanel = new StackPanel { Margin = new Thickness(0, 9, 10, 9), VerticalAlignment = VerticalAlignment.Center };
            labelPanel.Children.Add(new TextBlock
            {
                Text = label,
                FontSize = 13,
                FontWeight = FontWeights.Medium,
                Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(32, 36, 48)),
            });
            labelPanel.Children.Add(new TextBlock
            {
                Text = hint,
                FontSize = 11,
                Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(120, 128, 145)),
                Margin = new Thickness(0, 2, 0, 0),
            });
            Grid.SetRow(labelPanel, rowIdx);
            Grid.SetColumn(labelPanel, 0);
            grid.Children.Add(labelPanel);

            var init = currentRoutes.TryGetValue(key, out var existing) && existing != null
                ? existing.Clone()
                : new TaskRouteOption();

            var modelBox = new ComboBox
            {
                Margin = new Thickness(0, 9, 10, 9),
                Height = 32,
                VerticalContentAlignment = VerticalAlignment.Center,
                FontSize = 12.5,
            };
            var effortBox = new ComboBox
            {
                Margin = new Thickness(0, 9, 0, 9),
                Height = 32,
                VerticalContentAlignment = VerticalAlignment.Center,
                FontSize = 12.5,
            };

            PopulateModelChoices(modelBox, init);
            PopulateEffortChoices(effortBox, modelBox.SelectedItem as ModelChoice, init.Effort);

            modelBox.SelectionChanged += (_, _) =>
            {
                var prevEff = (effortBox.SelectedItem as EffortChoice)?.Value ?? "follow";
                PopulateEffortChoices(effortBox, modelBox.SelectedItem as ModelChoice, prevEff);
            };

            Grid.SetRow(modelBox, rowIdx);
            Grid.SetColumn(modelBox, 1);
            Grid.SetRow(effortBox, rowIdx);
            Grid.SetColumn(effortBox, 2);
            grid.Children.Add(modelBox);
            grid.Children.Add(effortBox);
            _rows[key] = (modelBox, effortBox);
        }

        stack.Children.Add(grid);

        var footer = new DockPanel { Margin = new Thickness(0, 16, 0, 0) };
        var resetBtn = new Button
        {
            Content = "全部重置为跟随",
            Padding = new Thickness(12, 6, 12, 6),
            FontSize = 12,
        };
        resetBtn.Click += (_, _) =>
        {
            foreach (var (mb, eb) in _rows.Values)
            {
                mb.SelectedIndex = 0;
                PopulateEffortChoices(eb, mb.SelectedItem as ModelChoice, "follow");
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
            var result = CollectRoutes();
            _onSave(result);
            Close();
        };
        rightBtns.Children.Add(cancelBtn);
        rightBtns.Children.Add(saveBtn);
        footer.Children.Add(rightBtns);
        stack.Children.Add(footer);

        root.Child = stack;
        Content = root;
    }

    private static void AddHeader(Grid grid, int col, string text)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = 11.5,
            FontWeight = FontWeights.SemiBold,
            Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(110, 118, 136)),
            Margin = new Thickness(0, 0, col < 2 ? 10 : 0, 6),
        };
        Grid.SetRow(tb, 0);
        Grid.SetColumn(tb, col);
        grid.Children.Add(tb);
    }

    private void PopulateModelChoices(ComboBox box, TaskRouteOption current)
    {
        var choices = new List<ModelChoice>
        {
            new() { Provider = "follow", ModelId = "follow", Display = "跟随当前对话主模型", Efforts = EffortOrder.ToList() },
        };
        foreach (var item in _catalog)
        {
            string label = string.IsNullOrWhiteSpace(item.Name) || item.Name == item.Id
                ? $"[{item.Provider}] {item.Id}"
                : $"[{item.Provider}] {item.Name}";
            choices.Add(new ModelChoice
            {
                Provider = item.Provider,
                ModelId = item.Id,
                Display = label,
                Efforts = item.Efforts.Count > 0 ? new List<string>(item.Efforts) : new List<string>(),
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
                var prov = string.Equals(current.Provider, "AGY", StringComparison.OrdinalIgnoreCase) ? "AGY"
                    : string.Equals(current.Provider, "Codex", StringComparison.OrdinalIgnoreCase) ? "Codex"
                    : "follow";
                hit = new ModelChoice
                {
                    Provider = prov,
                    ModelId = current.Model,
                    Display = prov == "follow" ? current.Model : $"[{prov}] {current.Model} (已存)",
                    Efforts = EffortOrder.ToList(),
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

    internal Dictionary<string, TaskRouteOption> CollectRoutes()
    {
        var map = new Dictionary<string, TaskRouteOption>(StringComparer.OrdinalIgnoreCase);
        foreach (var (key, _, _) in TaskDefs)
        {
            var (mb, eb) = _rows[key];
            var mc = mb.SelectedItem as ModelChoice;
            var ec = eb.SelectedItem as EffortChoice;
            map[key] = new TaskRouteOption
            {
                Provider = mc?.Provider ?? "follow",
                Model = mc?.ModelId ?? "follow",
                Effort = ec?.Value ?? "follow",
            };
        }
        return map;
    }
}
