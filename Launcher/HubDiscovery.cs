using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

namespace WIS.Launcher
{
    /// <summary>
    /// Mrežni mehanizam za pronalaženje adrese ServisHub servera (UDP broadcast, Gateway, INI, fiksne IP).
    /// BEZBEDNOSNA GRANICA (Nalaz 3): HubDiscovery služi ISKLJUČIVO za pronalaženje kandidata adrese (hubUrl).
    /// Dostupnost endpointa NIJE dokaz autentičnosti paketa — svaki preuzeti manifest i ZIP paket
    /// moraju proći kriptografsku RSA-2048 i SHA-256 verifikaciju u PayloadManager-u pre upotrebe.
    /// </summary>
    public static class HubDiscovery
    {
        private const int PROD_UDP_PORT = 8888;
        private const int PROD_HTTP_PORT = 8080;
        private const int STAGING_UDP_PORT = 8889;
        private const int STAGING_HTTP_PORT = 8081;

        private sealed class HubIniConfig
        {
            public string Channel = "production";
            public string ExplicitUrl = "";
            public string ServerHosts = "";
            public int HttpPort = 0;
            public int DiscoveryPort = 0;
        }

        private static HubIniConfig LoadIniConfig()
        {
            HubIniConfig cfg = new HubIniConfig();
            string iniPath = WifiHelper.FindWifiConfigFile();
            if (string.IsNullOrEmpty(iniPath) || !File.Exists(iniPath))
            {
                cfg.Channel = PayloadManager.ActiveChannel;
                return cfg;
            }

            try
            {
                string[] lines = File.ReadAllLines(iniPath, Encoding.UTF8);
                string currentSection = "";

                foreach (string rawLine in lines)
                {
                    string line = rawLine.Trim();
                    if (string.IsNullOrEmpty(line) || line.StartsWith("#") || line.StartsWith(";"))
                        continue;

                    if (line.StartsWith("[") && line.EndsWith("]"))
                    {
                        currentSection = line.Substring(1, line.Length - 2).Trim();
                        continue;
                    }

                    int eqIdx = line.IndexOf('=');
                    if (eqIdx > 0 && currentSection.Equals("ServisHub", StringComparison.OrdinalIgnoreCase))
                    {
                        string key = line.Substring(0, eqIdx).Trim();
                        string val = line.Substring(eqIdx + 1).Trim();

                        if (key.Equals("Channel", StringComparison.OrdinalIgnoreCase))
                            cfg.Channel = val.Trim().ToLowerInvariant() == "staging" ? "staging" : "production";
                        else if (key.Equals("Url", StringComparison.OrdinalIgnoreCase))
                            cfg.ExplicitUrl = val;
                        else if (key.Equals("ServerHost", StringComparison.OrdinalIgnoreCase))
                            cfg.ServerHosts = val;
                        else if (key.Equals("ServerPort", StringComparison.OrdinalIgnoreCase))
                        {
                            int p;
                            if (int.TryParse(val, out p) && p > 0) cfg.HttpPort = p;
                        }
                        else if (key.Equals("DiscoveryPort", StringComparison.OrdinalIgnoreCase))
                        {
                            int dp;
                            if (int.TryParse(val, out dp) && dp > 0) cfg.DiscoveryPort = dp;
                        }
                    }
                }
            }
            catch { }

            PayloadManager.ActiveChannel = cfg.Channel;
            return cfg;
        }

        private static int EffectiveUdpPort(HubIniConfig cfg)
        {
            if (cfg.DiscoveryPort > 0) return cfg.DiscoveryPort;
            return cfg.Channel == "staging" ? STAGING_UDP_PORT : PROD_UDP_PORT;
        }

        private static int EffectiveHttpPort(HubIniConfig cfg)
        {
            if (cfg.HttpPort > 0) return cfg.HttpPort;
            return cfg.Channel == "staging" ? STAGING_HTTP_PORT : PROD_HTTP_PORT;
        }

        public static string DiscoverHubUrl(Action<string> statusCallback)
        {
            HubIniConfig cfg = LoadIniConfig();
            string channel = cfg.Channel;
            int udpPort = EffectiveUdpPort(cfg);
            int httpPort = EffectiveHttpPort(cfg);

            // 0. Ako je u Wifi-Servis.ini eksplicitno zadat [ServisHub] Url=...
            if (!string.IsNullOrEmpty(cfg.ExplicitUrl))
            {
                string explicitResult = cfg.ExplicitUrl.Trim().TrimEnd('/');
                if (ValidateHubEndpoint(explicitResult, channel))
                {
                    if (statusCallback != null) statusCallback(string.Format("ServisHub ({0}) kandidat iz Wifi-Servis.ini Url: {1}", channel, explicitResult));
                    return explicitResult;
                }
            }

            if (statusCallback != null) statusCallback(string.Format("Slanje UDP broadcasta za ServisHub [{0}] (port {1})...", channel, udpPort));

            // 1. Pokusaj preko UDP broadcasta
            string udpResult = TryUdpBroadcast(statusCallback, channel, udpPort, httpPort);
            if (!string.IsNullOrEmpty(udpResult))
            {
                if (statusCallback != null) statusCallback("ServisHub kandidat pronađen preko UDP-a: " + udpResult);
                return udpResult;
            }

            // 2. Fallback na Default Gateway
            if (statusCallback != null) statusCallback("Traženje Default Gateway adrese...");
            string gwResult = TryDefaultGateway(statusCallback, channel, httpPort);
            if (!string.IsNullOrEmpty(gwResult))
            {
                if (statusCallback != null) statusCallback("ServisHub kandidat pronađen na Gateway-u: " + gwResult);
                return gwResult;
            }

            // 3. Fallback na Wifi-Servis.ini [ServisHub] ServerHost konfiguraciju
            string iniResult = TryIniHostsConfig(cfg, channel, httpPort);
            if (!string.IsNullOrEmpty(iniResult))
            {
                if (statusCallback != null) statusCallback("ServisHub kandidat pronađen iz Wifi-Servis.ini: " + iniResult);
                return iniResult;
            }

            // 4. Provera poznate fiksne adrese TrueNAS servera (192.168.170.254)
            string[] knownNasIps = new string[] { "192.168.170.254", "192.168.88.50", "192.168.180.50", "192.168.170.188" };
            foreach (string ip in knownNasIps)
            {
                string candidate = string.Format("http://{0}:{1}", ip, httpPort);
                if (ValidateHubEndpoint(candidate, channel))
                {
                    if (statusCallback != null) statusCallback("ServisHub kandidat pronađen na NAS adresi: " + candidate);
                    return candidate;
                }
            }

            // 5. Fallback na localhost (lokalno testiranje)
            string localCandidate = string.Format("http://127.0.0.1:{0}", httpPort);
            if (ValidateHubEndpoint(localCandidate, channel))
            {
                return localCandidate;
            }

            return null;
        }

        public static string GetNasHost(string hubUrl)
        {
            if (!string.IsNullOrEmpty(hubUrl))
            {
                try
                {
                    Uri u = new Uri(hubUrl);
                    return u.Host;
                }
                catch { }
            }
            return "192.168.170.254";
        }

        private static bool IsUdpOfferAllowedForChannel(string resp, string expectedChannel)
        {
            if (string.IsNullOrEmpty(resp) || !resp.Contains("GWADT_HUB_OFFER"))
                return false;
            Match envMatch = Regex.Match(resp, @"\benv=([a-zA-Z0-9_-]+)", RegexOptions.IgnoreCase);
            string offerEnv = envMatch.Success ? envMatch.Groups[1].Value.Trim().ToLowerInvariant() : "";
            if (string.Equals(expectedChannel, "staging", StringComparison.OrdinalIgnoreCase))
            {
                return offerEnv == "staging";
            }
            // Na produkciji odbij eksplicitni staging offer
            return offerEnv != "staging";
        }

        private static string TryUdpBroadcast(Action<string> statusCallback, string expectedChannel, int udpPort, int defaultHttpPort)
        {
            for (int attempt = 1; attempt <= 2; attempt++)
            {
                try
                {
                    using (UdpClient client = new UdpClient())
                    {
                        client.EnableBroadcast = true;
                        client.Client.ReceiveTimeout = 1500;

                        byte[] reqData = Encoding.UTF8.GetBytes(string.Format("GWADT_DISCOVER client={0} env={1}", Environment.MachineName, expectedChannel));
                        IPEndPoint broadcastEp = new IPEndPoint(IPAddress.Broadcast, udpPort);

                        client.Send(reqData, reqData.Length, broadcastEp);

                        try
                        {
                            foreach (NetworkInterface ni in NetworkInterface.GetAllNetworkInterfaces())
                            {
                                if (ni.OperationalStatus == OperationalStatus.Up)
                                {
                                    foreach (UnicastIPAddressInformation u in ni.GetIPProperties().UnicastAddresses)
                                    {
                                        if (u.Address.AddressFamily == AddressFamily.InterNetwork && u.IPv4Mask != null)
                                        {
                                            byte[] ipBytes = u.Address.GetAddressBytes();
                                            byte[] maskBytes = u.IPv4Mask.GetAddressBytes();
                                            byte[] subBroadcast = new byte[4];
                                            for (int i = 0; i < 4; i++)
                                                subBroadcast[i] = (byte)(ipBytes[i] | (maskBytes[i] ^ 255));

                                            IPAddress subBcAddr = new IPAddress(subBroadcast);
                                            client.Send(reqData, reqData.Length, new IPEndPoint(subBcAddr, udpPort));
                                        }
                                    }
                                }
                            }
                        }
                        catch { }

                        IPEndPoint remoteEp = new IPEndPoint(IPAddress.Any, 0);
                        byte[] respBytes = client.Receive(ref remoteEp);
                        string resp = Encoding.UTF8.GetString(respBytes).Trim();

                        if (IsUdpOfferAllowedForChannel(resp, expectedChannel))
                        {
                            int port = defaultHttpPort;
                            Match m = Regex.Match(resp, @"port=(\d+)");
                            if (m.Success)
                            {
                                int.TryParse(m.Groups[1].Value, out port);
                            }

                            string hubIp = remoteEp.Address.ToString();
                            string hubUrl = string.Format("http://{0}:{1}", hubIp, port);

                            if (ValidateHubEndpoint(hubUrl, expectedChannel))
                            {
                                return hubUrl;
                            }
                        }
                    }
                }
                catch
                {
                    // Timeout ili mreza nedostupna na ovom pokusaju
                }
            }

            return null;
        }

        private static string TryDefaultGateway(Action<string> statusCallback, string expectedChannel, int httpPort)
        {
            try
            {
                int[] testPorts = (expectedChannel == "staging")
                    ? new int[] { httpPort }
                    : new int[] { httpPort, 8000 };

                foreach (NetworkInterface ni in NetworkInterface.GetAllNetworkInterfaces())
                {
                    if (ni.OperationalStatus != OperationalStatus.Up) continue;

                    foreach (GatewayIPAddressInformation gw in ni.GetIPProperties().GatewayAddresses)
                    {
                        if (gw.Address.AddressFamily == AddressFamily.InterNetwork)
                        {
                            string gwIp = gw.Address.ToString();
                            if (gwIp == "0.0.0.0") continue;

                            foreach (int port in testPorts)
                            {
                                string candidateUrl = string.Format("http://{0}:{1}", gwIp, port);
                                if (ValidateHubEndpoint(candidateUrl, expectedChannel))
                                {
                                    return candidateUrl;
                                }
                            }
                        }
                    }
                }
            }
            catch { }
            return null;
        }

        private static string TryIniHostsConfig(HubIniConfig cfg, string expectedChannel, int httpPort)
        {
            if (cfg == null || string.IsNullOrEmpty(cfg.ServerHosts)) return null;

            try
            {
                string[] hosts = cfg.ServerHosts.Split(new char[] { ',' }, StringSplitOptions.RemoveEmptyEntries);
                foreach (string h in hosts)
                {
                    string host = h.Trim();
                    if (host.Equals("auto", StringComparison.OrdinalIgnoreCase) || string.IsNullOrEmpty(host))
                        continue;

                    string candidateUrl = string.Format("http://{0}:{1}", host, httpPort);
                    if (ValidateHubEndpoint(candidateUrl, expectedChannel))
                    {
                        return candidateUrl;
                    }
                }
            }
            catch { }
            return null;
        }

        private static bool CheckEndpointEnvironment(string baseUrl, string expectedChannel, out bool endpointReachable)
        {
            endpointReachable = false;
            string[] statusPaths = new string[] { "/api/status", "/api/health" };
            foreach (string relPath in statusPaths)
            {
                try
                {
                    string statusUrl = baseUrl.TrimEnd('/') + relPath;
                    HttpWebRequest req = (HttpWebRequest)WebRequest.Create(statusUrl);
                    req.Method = "GET";
                    req.Timeout = 1500;
                    req.ReadWriteTimeout = 1500;
                    req.Headers.Add("X-Environment", expectedChannel);
                    req.Headers.Add("X-Client-System", "wis");
                    using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                    {
                        if (resp.StatusCode == HttpStatusCode.OK)
                        {
                            endpointReachable = true;
                            using (Stream stream = resp.GetResponseStream())
                            {
                                if (stream != null)
                                {
                                    using (StreamReader reader = new StreamReader(stream, Encoding.UTF8))
                                    {
                                        string body = reader.ReadToEnd();
                                        Match mEnv = Regex.Match(body, "\"environment\"\\s*:\\s*\"([^\"]+)\"", RegexOptions.IgnoreCase);
                                        string serverEnv = mEnv.Success ? mEnv.Groups[1].Value.Trim().ToLowerInvariant() : "";
                                        if (string.Equals(expectedChannel, "staging", StringComparison.OrdinalIgnoreCase))
                                        {
                                            // Fail-closed: staging MORA eksplicitno vratiti environment="staging"
                                            return serverEnv == "staging";
                                        }
                                        // Production odbija ako server vrati "staging"
                                        return serverEnv != "staging";
                                    }
                                }
                            }
                        }
                    }
                }
                catch { }
            }
            return false;
        }

        /// <summary>
        /// Proverava mrežnu dostupnost i strogu kanalnu usaglašenost (/api/status ili /api/health environment).
        /// Ne garantuje integritet payload-a (za to je obavezan RSA potpis manifesta).
        /// </summary>
        public static bool ValidateHubEndpoint(string baseUrl)
        {
            return ValidateHubEndpoint(baseUrl, PayloadManager.ActiveChannel);
        }

        public static bool ValidateHubEndpoint(string baseUrl, string expectedChannel)
        {
            if (string.IsNullOrEmpty(baseUrl)) return false;
            string channel = string.Equals((expectedChannel ?? "").Trim(), "staging", StringComparison.OrdinalIgnoreCase)
                ? "staging"
                : "production";

            try
            {
                Uri parsedUri;
                if (!Uri.TryCreate(baseUrl.Trim(), UriKind.Absolute, out parsedUri))
                    return false;
                if (!string.Equals(parsedUri.Scheme, "http", StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(parsedUri.Scheme, "https", StringComparison.OrdinalIgnoreCase))
                    return false;

                bool statusReachable;
                if (CheckEndpointEnvironment(baseUrl, channel, out statusReachable))
                {
                    return true;
                }
                // Ako je /api/status ili /api/health odgovorio ali pao na environment proveri, fail-closed!
                if (statusReachable)
                {
                    return false;
                }
                // Na staging kanalu ne dozvoli fallback bez eksplicitnog environment="staging"
                if (channel == "staging")
                {
                    return false;
                }

                string testUrl = baseUrl.TrimEnd('/') + "/api/payload/version";
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(testUrl);
                req.Method = "GET";
                req.Timeout = 1500;
                req.ReadWriteTimeout = 1500;
                req.Headers.Add("X-Environment", channel);
                req.Headers.Add("X-Client-System", "wis");
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                {
                    return resp.StatusCode == HttpStatusCode.OK;
                }
            }
            catch
            {
                if (channel == "staging") return false;
                try
                {
                    string testUrl2 = baseUrl.TrimEnd('/') + "/api/devices";
                    HttpWebRequest req2 = (HttpWebRequest)WebRequest.Create(testUrl2);
                    req2.Method = "GET";
                    req2.Timeout = 1000;
                    req2.ReadWriteTimeout = 1000;
                    req2.Headers.Add("X-Environment", channel);
                    req2.Headers.Add("X-Client-System", "wis");
                    using (HttpWebResponse resp2 = (HttpWebResponse)req2.GetResponse())
                    {
                        return resp2.StatusCode == HttpStatusCode.OK;
                    }
                }
                catch { }
            }
            return false;
        }
    }
}
