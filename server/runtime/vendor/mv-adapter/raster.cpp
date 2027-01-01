#include <algorithm>
#include <cmath>
#include <cstdint>
using namespace std;
extern "C" void raster(int side, int n, int nf, int *idx, float *screen, float *attr, float *depth, float *output){
 for (int f=0;f<nf;f++){
 int i=idx[3*f],j=idx[3*f+1],k=idx[3*f+2];
 if(i<0||i>=n||j<0||j>=n||k<0||k>=n) continue;
 auto a=screen+i*3,b=screen+j*3,c=screen+k*3;
 float dx=b[0]-a[0],dy=b[1]-a[1],ex=c[0]-a[0],ey=c[1]-a[1],den=dx*ey-dy*ex;
 if(abs(den)<1.e-11f) continue;
 float s=1.f/den;
 int x0=max(0,(int)ceil(min({a[0],b[0],c[0]}))),x1=min(side-1,(int)floor(max({a[0],b[0],c[0]})));
 int y0=max(0,(int)ceil(min({a[1],b[1],c[1]}))),y1=min(side-1,(int)floor(max({a[1],b[1],c[1]})));
 for(int y=y0;y<=y1;y++)for (int x=x0;x<=x1;x++){
   float v=((x-a[0])*ey-(y-a[1])*ex)*s,w=((y-a[1])*dx-(x-a[0])*dy)*s,u=1.f-v-w;
   if(min({v,u,w})<-1e-6f)continue;
   float z=u*a[2]+v*b[2]+w*c[2];
   int o=side*y+x; if(z<depth[o])continue;
   depth[o]=z;
   if(output){
   float *q=output+6*o;
   for(int p=0;p<6;p++)q[p]=attr[6*i+p]*u+attr[6*j+p]*v+attr[6*k+p]*w;
   float length=sqrt(q[3]*q[3]+q[4]*q[4]+q[5]*q[5]); if(length>0)for(int p=3;p<6;p++)q[p]/=length;
   }
 }
 }
}
extern "C" void project(int side, int n, const float *uv, const float *mat, const float *depth, const uint8_t *colors, float *sum){
 const float scale=side/1.1f;
 for(int i=0;i<n;i++){
  const float *p=uv+6*i;
  auto dot=[&](const float *v,int r){return v[0]*mat[3*r]+v[1]*mat[3*r+1]+v[2]*mat[3*r+2];};
  float z=dot(p,2),cosine=dot(p+3,2);
  if(cosine<=0.12f)continue;
  float sx=dot(p,0)*scale+0.5f*(side-1),sy=dot(p,1)*scale+0.5f*(side-1);
  int x=(int)floor(sx),y=(int)floor(sy);
  if(x<2||y<2||x>=side-3||y>=side-3) continue;
  float wt=0,rgb[3]={0,0,0},allow=min(0.006f,1.15f/(scale*cosine));
  int edge=0;
  for(int dy=-2;dy<=3;dy++) for(int dx=-2;dx<=3;dx++){
    int at=(dy+y)*side+x+dx;
    float diff=abs(z-depth[at]);
    if(diff>allow*2.5f)edge++;
    if(dx<0||dx>1||dy<0||dy>1||diff>allow)continue;
    float w=(1.f-abs((x+dx)-sx))*(1.f-abs((y+dy)-sy)); wt+=w;
    for(int c=0;c<3;c++)rgb[c]+=w*colors[3*at+c];
  }
  if(wt<0.2f)continue;
  float strength=powf(cosine,7.f)*expf(-0.21f*edge);
  for(int c=0;c<3;c++)sum[4*i+c]+=rgb[c]*strength;
  sum[4*i+3]+=wt*strength;
 }
}
