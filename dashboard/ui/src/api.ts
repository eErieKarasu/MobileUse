export class ApiError extends Error { constructor(public status:number,message:string){super(message)} }
export async function read<T>(path:string,signal?:AbortSignal):Promise<T>{
  const response=await fetch(path,{signal,credentials:'same-origin'});
  const value=await response.json();
  if(!response.ok)throw new ApiError(response.status,value.error||'无法读取运行记录');
  return value as T;
}
