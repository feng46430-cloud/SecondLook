// Optional x64 offline worker, built with BuildVoiceStream.ps1.
// No file/audio writes. Only the prewritten, one-line suggestion leaves the worker.
using System;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.IO;
using System.Threading.Tasks;
using SherpaOnnx;
#if !SYNTHETIC
using NAudio.Wave;
#endif

internal static class VoiceStream {
    internal static OnlineRecognizer Load(){
        var cfg=(OnlineRecognizerConfig)Activator.CreateInstance(typeof(OnlineRecognizerConfig));
        string dir=AppDomain.CurrentDomain.BaseDirectory;
        cfg.FeatConfig.SampleRate=16000;
        cfg.FeatConfig.FeatureDim=80;
        cfg.ModelConfig.Transducer.Encoder=Path.Combine(dir,"encoder.int8.onnx");
        cfg.ModelConfig.Transducer.Decoder=Path.Combine(dir,"decoder.onnx");
        cfg.ModelConfig.Transducer.Joiner=Path.Combine(dir,"joiner.int8.onnx");
        cfg.ModelConfig.Tokens=Path.Combine(dir,"tokens.txt");
        cfg.ModelConfig.NumThreads=2;
        cfg.ModelConfig.Provider="cpu";
        // Fixed by the pinned encoder metadata. Skip the extra inference
        // session used to auto-detect the model family on every cold launch.
        cfg.ModelConfig.ModelType="zipformer2";
        cfg.DecodingMethod="greedy_search";
        return new OnlineRecognizer(cfg);
    }

#if SYNTHETIC
    internal static Action<string> Compare;
#endif
    internal static void Decode(OnlineRecognizer model,BlockingCollection<float[]> audio,Action<string> emit){
        using(var stream=model.CreateStream())
        using(var engine=new VoiceEngine(null,emit)){
            string last="";
            foreach(var block in audio.GetConsumingEnumerable()){
                stream.AcceptWaveform(16000,block);
                bool changed=false;
                while(model.IsReady(stream)){model.Decode(stream);changed=true;}
                // If the cold start created a backlog, evaluate only the latest
                // hypothesis once caught up. An old suggestion must not flash.
                if(!changed || audio.Count>0)continue;
                string words=model.GetResult(stream).Text;
                if(words==last)continue;
                last=words;
#if SYNTHETIC
                if(Compare!=null)Compare(words);
#endif
                engine.Update(words,false);
            }
        }
    }

    internal static int Listen(Func<BlockingCollection<float[]>,IDisposable> open){
        return VoiceEngine.Guard(delegate{
            var loading=Task.Run(()=>Load());
            if(!VoiceEngine.Confirm())return 3;
            // Bounded to six seconds, volatile memory, never drained after stop.
            using(var audio=new BlockingCollection<float[]>(60))
            using(var source=open(audio)){
                Console.WriteLine("!");
                using(var model=loading.GetAwaiter().GetResult()){
                    Decode(model,audio,line=>Console.WriteLine(line));
                }
            }
            return 0;
        });
    }
#if !SYNTHETIC
    static IDisposable Open(BlockingCollection<float[]> audio){
        var mic=new WaveInEvent{DeviceNumber=-1,WaveFormat=new WaveFormat(16000,16,1),
                               BufferMilliseconds=100,NumberOfBuffers=4};
        mic.DataAvailable+=(s,e)=>{
            var samples=new float[e.BytesRecorded/2];
            for(int i=0;i<samples.Length;i++)
                samples[i]=BitConverter.ToInt16(e.Buffer,i*2)/32768f;
            if(!audio.TryAdd(samples))Environment.Exit(5);
        };
        mic.RecordingStopped+=(s,e)=>Environment.Exit(6);
        mic.StartRecording();
        return mic;
    }
    static int Main(string[] args){
        if(args.Length==1 && args[0]=="--check"){
            // Verify the installed binary and its native dependencies offline.
            // No device enumeration or microphone object is needed.
            Console.WriteLine(typeof(WaveInEvent).Assembly.GetName().Name);
            Console.WriteLine(typeof(WaveFormat).Assembly.GetName().Name);
            var sw=Stopwatch.StartNew();
            using(var model=Load())
            using(var segment=model.CreateStream()){
                segment.AcceptWaveform(16000,new float[32000]);
                if(!model.IsReady(segment))return 7;
                while(model.IsReady(segment))model.Decode(segment);
                if(!String.IsNullOrWhiteSpace(model.GetResult(segment).Text))return 8;
            }
            Console.WriteLine("stream offline check ms "+sw.ElapsedMilliseconds);
            return 0;
        }
        return args.Length==0?Listen(Open):2;
    }
#endif
}
