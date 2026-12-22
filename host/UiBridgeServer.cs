// Aligned WebSocket bridge for ui/ using .NET 10 built-in HttpListener + WebSocket with one-shot token.
using System;
using System.Collections.Concurrent;
using System.IO;
using System.Net;
using System.Net.WebSockets;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace SecondLook;

internal sealed class UiBridgeServer : IDisposable
{
    private const int MaxMessageBytes = 4 * 1024 * 1024;

    private sealed class ClientConn : IDisposable
    {
        internal WebSocket Socket { get; }
        internal SemaphoreSlim SendLock { get; } = new(1, 1);
        internal ClientConn(WebSocket socket) => Socket = socket;
        public void Dispose()
        {
            try { Socket.Dispose(); } catch { }
            try { SendLock.Dispose(); } catch { }
        }
    }

    private readonly HttpListener _listener = new();
    private readonly ConcurrentDictionary<string, ClientConn> _clients = new();
    private readonly CancellationTokenSource _cts = new();
    private readonly Func<string> _getLatestState;
    private readonly Action<string> _onClientMessage;
    private readonly object _tokenLock = new();
    private string _activeToken = "";
    private Task? _acceptTask;

    internal int Port { get; private set; }
    internal string CurrentToken { get { lock (_tokenLock) return _activeToken; } }
    internal int ClientCount => _clients.Count;
    internal event Action<string>? TokenIssued;
    internal event Action? ClientConnected;
    internal event Action<string>? ClientDisconnected;

    internal UiBridgeServer(Func<string> getLatestState, Action<string> onClientMessage)
    {
        _getLatestState = getLatestState;
        _onClientMessage = onClientMessage;
        IssueNewToken();
    }

    internal string IssueNewToken()
    {
        Span<byte> bytes = stackalloc byte[32];
        RandomNumberGenerator.Fill(bytes);
        var tok = Convert.ToHexStringLower(bytes);
        lock (_tokenLock) _activeToken = tok;
        // Close stale sockets on reload/reissue so old tokens lose access immediately.
        foreach (var kv in _clients)
        {
            if (_clients.TryRemove(kv.Key, out var conn))
                _ = SafeCloseAsync(conn);
        }
        TokenIssued?.Invoke(tok);
        return tok;
    }

    internal void Start()
    {
        // Reserve an ephemeral loopback port.
        var probe = new System.Net.Sockets.TcpListener(IPAddress.Loopback, 0);
        probe.Start();
        Port = ((IPEndPoint)probe.LocalEndpoint).Port;
        probe.Stop();

        _listener.Prefixes.Add($"http://127.0.0.1:{Port}/");
        _listener.Start();
        _acceptTask = Task.Run(AcceptLoopAsync);
    }

    private async Task AcceptLoopAsync()
    {
        while (!_cts.IsCancellationRequested)
        {
            HttpListenerContext ctx;
            try { ctx = await _listener.GetContextAsync().ConfigureAwait(false); }
            catch { break; }
            _ = Task.Run(() => HandleContextAsync(ctx));
        }
    }

    private async Task HandleContextAsync(HttpListenerContext ctx)
    {
        try
        {
            var origin = ctx.Request.Headers["Origin"];
            bool originOk = string.IsNullOrEmpty(origin)
                || string.Equals(origin, "null", StringComparison.OrdinalIgnoreCase)
                || string.Equals(origin, "https://secondlook.ui", StringComparison.OrdinalIgnoreCase);
            var token = ctx.Request.QueryString["token"] ?? "";
            var expected = CurrentToken;
            bool tokenOk = token.Length == 64 && expected.Length == 64 && CryptographicOperations.FixedTimeEquals(
                Encoding.UTF8.GetBytes(token),
                Encoding.UTF8.GetBytes(expected));

            if (!ctx.Request.IsWebSocketRequest || !originOk || !tokenOk)
            {
                ctx.Response.StatusCode = 403;
                ctx.Response.Close();
                return;
            }

            var wsCtx = await ctx.AcceptWebSocketAsync(null).ConfigureAwait(false);
            var conn = new ClientConn(wsCtx.WebSocket);
            var id = Guid.NewGuid().ToString("N");
            _clients[id] = conn;
            ClientConnected?.Invoke();

            try
            {
                // Always push latest state immediately after connecting.
                await SendTextAsync(conn, _getLatestState()).ConfigureAwait(false);
                var buf = new byte[32 * 1024];
                using var ms = new MemoryStream();
                while (conn.Socket.State == WebSocketState.Open && !_cts.IsCancellationRequested)
                {
                    ms.SetLength(0);
                    bool tooBig = false;
                    WebSocketReceiveResult res;
                    do
                    {
                        res = await conn.Socket.ReceiveAsync(buf, _cts.Token).ConfigureAwait(false);
                        if (res.MessageType == WebSocketMessageType.Close)
                        {
                            await SafeCloseAsync(conn).ConfigureAwait(false);
                            return;
                        }
                        if (!tooBig)
                        {
                            if (ms.Length + res.Count > MaxMessageBytes)
                            {
                                tooBig = true;
                                ms.SetLength(0);
                            }
                            else
                            {
                                ms.Write(buf, 0, res.Count);
                            }
                        }
                    } while (!res.EndOfMessage);

                    if (tooBig)
                    {
                        await SafeCloseAsync(conn, WebSocketCloseStatus.MessageTooBig, "message too big").ConfigureAwait(false);
                        return;
                    }

                    if (res.MessageType == WebSocketMessageType.Text && ms.Length > 0)
                    {
                        var text = Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length);
                        _onClientMessage(text);
                    }
                }
            }
            finally
            {
                _clients.TryRemove(id, out _);
                ClientDisconnected?.Invoke(id);
                await SafeCloseAsync(conn).ConfigureAwait(false);
            }
        }
        catch
        {
            try { ctx.Response.Abort(); } catch { }
        }
    }

    internal void Broadcast(string json)
    {
        foreach (var kv in _clients)
        {
            var conn = kv.Value;
            if (conn.Socket.State == WebSocketState.Open)
                _ = SendTextAsync(conn, json);
            else if (_clients.TryRemove(kv.Key, out var removed))
                _ = SafeCloseAsync(removed);
        }
    }

    private static async Task SendTextAsync(ClientConn conn, string json)
    {
        bool locked = false;
        try
        {
            await conn.SendLock.WaitAsync().ConfigureAwait(false);
            locked = true;
            if (conn.Socket.State != WebSocketState.Open) return;
            var data = Encoding.UTF8.GetBytes(json);
            await conn.Socket.SendAsync(data, WebSocketMessageType.Text, true, CancellationToken.None).ConfigureAwait(false);
        }
        catch { }
        finally
        {
            if (locked)
            {
                try { conn.SendLock.Release(); } catch { }
            }
        }
    }

    private static async Task SafeCloseAsync(ClientConn conn, WebSocketCloseStatus status = WebSocketCloseStatus.NormalClosure, string reason = "bye")
    {
        try
        {
            if (conn.Socket.State is WebSocketState.Open or WebSocketState.CloseReceived)
                await conn.Socket.CloseAsync(status, reason, CancellationToken.None).ConfigureAwait(false);
        }
        catch { }
        finally { conn.Dispose(); }
    }

    public void Dispose()
    {
        _cts.Cancel();
        foreach (var kv in _clients)
            if (_clients.TryRemove(kv.Key, out var conn))
                conn.Dispose();
        try { _listener.Stop(); _listener.Close(); } catch { }
        _cts.Dispose();
    }
}
