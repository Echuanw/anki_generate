import subprocess,sys  
r=subprocess.run([sys.executable,'-m','pytest','tests','--tb=short','-q'],capture_output=True,text=True,timeout=120)  
open('output/pytest_out.txt','w',encoding='utf-8').write(r.stdout+r.stderr)  
print('EXIT:'+str(r.returncode))  
