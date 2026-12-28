using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

namespace ProcAudio
{
    [StructLayout(LayoutKind.Sequential)]
    struct AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS
    {
        public uint TargetProcessId;
        public int ProcessLoopbackMode; // 0 = INCLUDE_TARGET_PROCESS_TREE
    }

    [StructLayout(LayoutKind.Sequential)]
    struct AUDIOCLIENT_ACTIVATION_PARAMS
    {
        public int ActivationType; // 1 = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        public AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS ProcessLoopbackParams;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct BLOB
    {
        public uint cbSize;
        public IntPtr pBlobData;
    }

    [StructLayout(LayoutKind.Explicit)]
    struct PROPVARIANT
    {
        [FieldOffset(0)] public ushort vt;
        [FieldOffset(8)] public BLOB blob;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct WAVEFORMATEX
    {
        public ushort wFormatTag;
        public ushort nChannels;
        public uint nSamplesPerSec;
        public uint nAvgBytesPerSec;
        public ushort nBlockAlign;
        public ushort wBitsPerSample;
        public ushort cbSize;
    }

    [ComImport]
    [Guid("72A22D78-CDE4-431D-B8CC-843A71199B6D")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IActivateAudioInterfaceAsyncOperation
    {
        void GetActivateResult(out int activateResult, [MarshalAs(UnmanagedType.IUnknown)] out object activatedInterface);
    }

    [ComImport]
    [Guid("41D949AB-9862-444A-80F6-C261334DA5EB")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IActivateAudioInterfaceCompletionHandler
    {
        void ActivateCompleted(IActivateAudioInterfaceAsyncOperation activateOperation);
    }

    [ComImport]
    [Guid("94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAgileObject { }

    class CompletionHandler : IActivateAudioInterfaceCompletionHandler, IAgileObject
    {
        public ManualResetEvent Done = new ManualResetEvent(false);
        public int HResult = -1;
        public object ActivatedInterface = null;

        public void ActivateCompleted(IActivateAudioInterfaceAsyncOperation activateOperation)
        {
            try
            {
                activateOperation.GetActivateResult(out HResult, out ActivatedInterface);
            }
            catch (Exception ex)
            {
                HResult = Marshal.GetHRForException(ex);
            }
            finally
            {
                Done.Set();
            }
        }
    }

    [ComImport]
    [Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioClient
    {
        int Initialize(int ShareMode, uint StreamFlags, long hnsBufferDuration, long hnsPeriodicity, ref WAVEFORMATEX pFormat, IntPtr AudioSessionGuid);
        int GetBufferSize(out uint pNumBufferFrames);
        int GetStreamLatency(out long phnsLatency);
        int GetCurrentPadding(out uint pNumPaddingFrames);
        int IsFormatSupported(int ShareMode, ref WAVEFORMATEX pDesired, IntPtr ppClosestMatch);
        int GetMixFormat(out IntPtr ppDeviceFormat);
        int GetDevicePeriod(out long phnsDefaultDevicePeriod, out long phnsMinimumDevicePeriod);
        int Start();
        int Stop();
        int Reset();
        int SetEventHandle(IntPtr eventHandle);
        int GetService(ref Guid riid, [MarshalAs(UnmanagedType.IUnknown)] out object ppv);
    }

    [ComImport]
    [Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioCaptureClient
    {
        int GetBuffer(out IntPtr ppData, out uint pNumFramesToRead, out uint pdwFlags, out ulong pu64DevicePosition, out ulong pu64QPCPosition);
        int ReleaseBuffer(uint NumFramesRead);
        int GetNextPacketSize(out uint pNumFramesInNextPacket);
    }

    class Program
    {
        [DllImport("Mmdevapi.dll", ExactSpelling = true, PreserveSig = false)]
        static extern void ActivateAudioInterfaceAsync(
            [MarshalAs(UnmanagedType.LPWStr)] string deviceInterfacePath,
            ref Guid riid,
            ref PROPVARIANT activationParams,
            IActivateAudioInterfaceCompletionHandler completionHandler,
            out IActivateAudioInterfaceAsyncOperation activationOperation);

        static int Main(string[] args)
        {
            if (args.Length < 1) return 1;
            uint pid;
            if (!uint.TryParse(args[0], out pid)) return 1;

            int exitCode = 0;
            Thread mtaThread = new Thread(() =>
            {
                exitCode = RunCapture(pid);
            });
            mtaThread.SetApartmentState(ApartmentState.MTA);
            mtaThread.Start();
            mtaThread.Join();
            return exitCode;
        }

        static int RunCapture(uint pid)
        {
            var actParams = new AUDIOCLIENT_ACTIVATION_PARAMS();
            actParams.ActivationType = 1; // PROCESS_LOOPBACK
            actParams.ProcessLoopbackParams.TargetProcessId = pid;
            actParams.ProcessLoopbackParams.ProcessLoopbackMode = 0; // INCLUDE_TARGET_PROCESS_TREE

            int paramSize = Marshal.SizeOf(actParams);
            IntPtr pParams = Marshal.AllocHGlobal(paramSize);
            Marshal.StructureToPtr(actParams, pParams, false);

            var propVar = new PROPVARIANT();
            propVar.vt = 65; // VT_BLOB
            propVar.blob.cbSize = (uint)paramSize;
            propVar.blob.pBlobData = pParams;

            Guid iidAudioClient = new Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2");
            var handler = new CompletionHandler();
            IActivateAudioInterfaceAsyncOperation op;

            try
            {
                ActivateAudioInterfaceAsync("VAD\\Process_Loopback", ref iidAudioClient, ref propVar, handler, out op);
                if (!handler.Done.WaitOne(5000) || handler.HResult < 0 || handler.ActivatedInterface == null)
                {
                    return 2;
                }

                var audioClient = (IAudioClient)handler.ActivatedInterface;

                var fmt = new WAVEFORMATEX();
                fmt.wFormatTag = 3; // WAVE_FORMAT_IEEE_FLOAT
                fmt.nChannels = 2;
                fmt.nSamplesPerSec = 48000;
                fmt.wBitsPerSample = 32;
                fmt.nBlockAlign = (ushort)(fmt.nChannels * (fmt.wBitsPerSample / 8));
                fmt.nAvgBytesPerSec = fmt.nSamplesPerSec * fmt.nBlockAlign;
                fmt.cbSize = 0;

                const uint AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000;
                const uint AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000;
                const uint AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000;
                const uint AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000;

                uint flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY;
                int hr = audioClient.Initialize(0, flags, 200000, 0, ref fmt, IntPtr.Zero);
                if (hr < 0) return 3;

                AutoResetEvent sampleEvent = new AutoResetEvent(false);
                hr = audioClient.SetEventHandle(sampleEvent.SafeWaitHandle.DangerousGetHandle());
                if (hr < 0) return 4;

                Guid iidCapture = new Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317");
                object capObj;
                hr = audioClient.GetService(ref iidCapture, out capObj);
                if (hr < 0 || capObj == null) return 5;
                var capture = (IAudioCaptureClient)capObj;

                hr = audioClient.Start();
                if (hr < 0) return 6;

                Stream stdout = Console.OpenStandardOutput();
                float[] stereoTmp = new float[8192];
                byte[] outBytes = new byte[512 * 4];
                byte[] zeroBytes = new byte[512 * 4];
                float[] monoRing = new float[512];
                int monoPos = 0;

                while (true)
                {
                    bool signaled = sampleEvent.WaitOne(18);
                    bool gotFrames = false;
                    uint packetSize;
                    while (capture.GetNextPacketSize(out packetSize) >= 0 && packetSize > 0)
                    {
                        IntPtr pData;
                        uint numFrames;
                        uint dwFlags;
                        ulong devPos, qpcPos;
                        if (capture.GetBuffer(out pData, out numFrames, out dwFlags, out devPos, out qpcPos) < 0)
                            break;

                        gotFrames = true;
                        bool silent = (dwFlags & 0x2) != 0;
                        int totalFloats = (int)(numFrames * 2);
                        if (!silent && totalFloats > 0)
                        {
                            if (stereoTmp.Length < totalFloats) stereoTmp = new float[totalFloats];
                            Marshal.Copy(pData, stereoTmp, 0, totalFloats);
                        }

                        capture.ReleaseBuffer(numFrames);

                        for (int f = 0; f < numFrames; f++)
                        {
                            float sample = silent ? 0f : 0.5f * (stereoTmp[f * 2] + stereoTmp[f * 2 + 1]);
                            monoRing[monoPos++] = sample;
                            if (monoPos == 512)
                            {
                                Buffer.BlockCopy(monoRing, 0, outBytes, 0, 2048);
                                stdout.Write(outBytes, 0, 2048);
                                stdout.Flush();
                                monoPos = 0;
                            }
                        }
                    }

                    if (!signaled && !gotFrames)
                    {
                        // Target app is paused/silent: flush zeros so levels decay immediately to 0
                        monoPos = 0;
                        stdout.Write(zeroBytes, 0, 2048);
                        stdout.Flush();
                    }
                }
            }
            catch
            {
                return 9;
            }
            finally
            {
                Marshal.FreeHGlobal(pParams);
            }
        }
    }
}
